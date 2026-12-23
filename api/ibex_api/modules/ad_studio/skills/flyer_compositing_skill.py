"""Templated flyers (Generic / Service / Webinar) for Ad Studio. Unlike
skills/image_compositing_skill.py, where the image model draws the whole
poster, here the image model only draws the MIDDLE ARTWORK. Everything
exact — the saved logo, webinar badge, speaker photo and credentials,
contact strip, headline text, dates/times and QR codes — is composed by
PIL from flyer_templates.json and assets/flyers/, so it can never be
misspelled, invented or redrawn by the model.

Generic is the exception: a blank canvas (layout.blank) whose generated
image fills the whole flyer, with no logo, text, watermark or footer.

compose_flyer() is used twice per generation: first without artwork to
measure the artwork slot (its size depends on how many lines the headline
needs), then with the generated artwork for the final image. With
sample=True it draws placeholders instead of artwork/QR — that is the
"Sample · Not generated" layout the frontend shows while the user types."""
import os
import re
from datetime import date, datetime, time
from functools import lru_cache
from zoneinfo import ZoneInfo

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from ibex_api.modules.ad_studio.core.flyer_templates import FONT_DIR, get_template, load_asset, load_config
from ibex_api.modules.ad_studio.core.prompt_loader import render
from ibex_api.modules.ad_studio.tools.qr_tool import make_qr

# Appended to every artwork prompt, whatever the text model wrote. The
# white background lets the artwork blend into the flyer (multiply), so the
# watermark pattern behind it shows around the subject.
WHITE_BACKGROUND_RULE = (
    "Cut-out style: the subject sits on a plain pure white (#ffffff) background with only a soft natural "
    "shadow; no walls, rooms, scenery or colored backdrop behind it. Show any people whole from the waist or "
    "chest up, heads fully inside the frame with space above them; nothing touches the image edges."
)
NO_TEXT_RULE = (
    "Strictly no text of any kind in the image: no letters, numbers, words, captions, labels, logos, "
    "watermarks, signage or QR codes. No borders or frames."
)

_FONT_FILES = {
    "black": "Roboto-Black.ttf",
    "bold": "Roboto-Bold.ttf",
    "bolditalic": "Roboto-BoldItalic.ttf",
    "medium": "Roboto-Medium.ttf",
    "regular": "Roboto-Regular.ttf",
}

# Roboto has no emoji, so emoji are drawn from Noto Color Emoji (bundled,
# SIL Open Font License). It is a bitmap font that only renders at 109px;
# each emoji is drawn there once and scaled to the text size. Pillow here
# has no text-shaping library (raqm), so multi-part emoji (skin tones,
# ZWJ families, flags) are drawn as their first emoji only.
_EMOJI_FONT_FILE = "NotoColorEmoji.ttf"
_EMOJI_BASE = "[\u2600-\u27BF\u2B05-\u2B55\u2934\u2935\u3030\u303D\u3297\u3299\U0001F000-\U0001FAFF]"
_EMOJI_PART = "[\uFE0F\u20E3\U0001F3FB-\U0001F3FF\U000E0020-\U000E007F]"
_EMOJI_RE = re.compile(
    f"[\U0001F1E6-\U0001F1FF]{{2}}|{_EMOJI_BASE}{_EMOJI_PART}*(?:\u200d{_EMOJI_BASE}{_EMOJI_PART}*)*"
)


@lru_cache(maxsize=None)
def _font(weight, size):
    return ImageFont.truetype(os.path.join(FONT_DIR, _FONT_FILES[weight]), int(size))


def _rgb(name):
    value = load_config()["colors"].get(name, name)
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _emoji_font():
    return ImageFont.truetype(os.path.join(FONT_DIR, _EMOJI_FONT_FILE), 109)


def _runs(text):
    """Splits text into (is_emoji, piece) runs."""
    runs, pos = [], 0
    for m in _EMOJI_RE.finditer(text):
        if m.start() > pos:
            runs.append((False, text[pos:m.start()]))
        runs.append((True, m.group()))
        pos = m.end()
    if pos < len(text):
        runs.append((False, text[pos:]))
    return runs


def strip_emoji(text):
    """Text without emoji (for outlined watermarks, where a color emoji
    doesn't fit), with doubled spaces collapsed."""
    return " ".join(_EMOJI_RE.sub(" ", text).split())


@lru_cache(maxsize=256)
def _emoji_image(cluster, height):
    """One emoji as RGBA, `height` px tall. Regional-indicator pairs (flags)
    can't be composed without raqm and are skipped (None)."""
    base = cluster[0]
    if "\U0001F1E6" <= base <= "\U0001F1FF":
        return None
    canvas = Image.new("RGBA", (160, 160))
    ImageDraw.Draw(canvas).text((0, 0), base, font=_emoji_font(), embedded_color=True)
    box = canvas.getbbox()
    if not box:
        return None
    glyph = canvas.crop(box)
    return glyph.resize((max(1, round(glyph.width * height / glyph.height)), height), Image.LANCZOS)


def _emoji_height(font):
    return max(8, int(font.size * 0.9))


def _width(draw, text, font):
    """Rendered width, counting emoji at their drawn size."""
    width = 0
    for is_emoji, piece in _runs(text):
        if is_emoji:
            image = _emoji_image(piece, _emoji_height(font))
            width += image.width + font.size * 0.08 if image else 0
        else:
            width += draw.textlength(piece, font=font)
    return width


def _draw_text(draw, xy, text, font, fill, anchor="ls"):
    """draw.text for a baseline anchor (ls / ms / rs) that also draws color
    emoji. Plain text goes straight to draw.text."""
    if not _EMOJI_RE.search(text):
        draw.text(xy, text, font=font, fill=fill, anchor=anchor)
        return
    x, baseline = xy
    total = _width(draw, text, font)
    x -= {"l": 0, "m": total / 2, "r": total}[anchor[0]]
    height = _emoji_height(font)
    canvas = draw._image  # the image this ImageDraw draws on
    for is_emoji, piece in _runs(text):
        if not is_emoji:
            draw.text((x, baseline), piece, font=font, fill=fill, anchor="ls")
            x += draw.textlength(piece, font=font)
            continue
        image = _emoji_image(piece, height)
        if image:
            gap = font.size * 0.04
            top = int(baseline + font.size * 0.12 - height)
            canvas.paste(image, (int(x + gap), top), image)
            x += image.width + gap * 2


def _cap_height(font):
    bb = font.getbbox("H", anchor="ls")
    return bb[3] - bb[1]


def _wrap(draw, text, font, max_w):
    """Wraps into as few lines as fit max_w, then evens out the line
    lengths (narrowest width that still needs no extra line), so a title
    reads "Filed a business / tax extension?" rather than leaving a short
    word alone on the last line."""
    lines = _greedy_wrap(draw, text, font, max_w)
    if len(lines) < 2:
        return lines
    lo, hi = max(_width(draw, w, font) for w in text.split()), max_w
    while hi - lo > 2:
        mid = (lo + hi) / 2
        if len(_greedy_wrap(draw, text, font, mid)) <= len(lines):
            hi = mid
        else:
            lo = mid
    return _greedy_wrap(draw, text, font, hi)


def _greedy_wrap(draw, text, font, max_w):
    lines, line = [], ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if line and _width(draw, trial, font) > max_w:
            lines.append(line)
            line = word
        else:
            line = trial
    if line:
        lines.append(line)
    return lines


def _fit(draw, text, weight, max_w, max_lines, start, smallest, step=2):
    """Largest font size (start..smallest) at which text wraps into at most
    max_lines lines that each fit max_w. Below that, the last line gets an
    ellipsis — input fields are length-capped, so this is only a safety net."""
    size = start
    while True:
        font = _font(weight, size)
        lines = _wrap(draw, text, font, max_w)
        if (len(lines) <= max_lines and all(_width(draw, ln, font) <= max_w for ln in lines)) or size <= smallest:
            if len(lines) > max_lines:
                lines = lines[:max_lines]
                while lines[-1] and _width(draw, lines[-1] + "…", font) > max_w:
                    lines[-1] = lines[-1][:-1]
                lines[-1] = lines[-1].rstrip() + "…"
            return font, lines
        size -= step


def _text_line(draw, x, top, text, font, fill, align="center"):
    """Draws one line whose capital letters start at `top`. x is the centre,
    left or right edge depending on align. Returns the line's cap height."""
    cap = _cap_height(font)
    anchor = {"center": "ms", "left": "ls", "right": "rs"}[align]
    _draw_text(draw, (x, top + cap), text, font, fill, anchor)
    return cap


def _boxed_line(draw, right_or_center, top, text, font, fill, box_fill, align="center", pad_x=None, pad_y=None):
    """A line of text on its own rounded colour block. Returns (left, bottom)."""
    cap = _cap_height(font)
    pad_x = pad_x if pad_x is not None else int(font.size * 0.32)
    pad_y = pad_y if pad_y is not None else int(font.size * 0.24)
    w = _width(draw, text, font) + pad_x * 2
    h = cap + pad_y * 2
    left = right_or_center - w / 2 if align == "center" else right_or_center - w
    draw.rounded_rectangle([left, top, left + w, top + h], radius=int(font.size * 0.12), fill=box_fill)
    _draw_text(draw, (left + pad_x, top + pad_y + cap), text, font, fill)
    return left, top + h


# ---------------------------------------------------------------------------
# Image helpers
# ---------------------------------------------------------------------------

def _contain(img, box, halign="left", valign="top"):
    """Scales img to fit inside box (keeping its shape) and returns
    (resized, (x, y)) aligned within the box."""
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    scale = min(bw / img.width, bh / img.height)
    resized = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    x = {"left": x0, "center": x0 + (bw - resized.width) // 2, "right": x1 - resized.width}[halign]
    y = {"top": y0, "middle": y0 + (bh - resized.height) // 2, "bottom": y1 - resized.height}[valign]
    return resized, (x, y)


def _paste(canvas, img, box, halign="left", valign="top"):
    resized, pos = _contain(img, box, halign, valign)
    canvas.paste(resized, pos, resized if resized.mode == "RGBA" else None)
    return pos[0], pos[1], pos[0] + resized.width, pos[1] + resized.height


def _cover(img, w, h):
    """Scales and centre-crops img to exactly w x h (artwork has no text, so
    trimming its edges loses nothing that matters)."""
    img = img.convert("RGB")
    scale = max(w / img.width, h / img.height)
    img = img.resize((max(w, round(img.width * scale)), max(h, round(img.height * scale))), Image.LANCZOS)
    left, top = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((left, top, left + w, top + h))


def _dashed_rect(draw, box, color, dash=14, gap=10, width=3):
    x0, y0, x1, y1 = box
    for x in range(int(x0), int(x1), dash + gap):
        draw.line([(x, y0), (min(x + dash, x1), y0)], fill=color, width=width)
        draw.line([(x, y1), (min(x + dash, x1), y1)], fill=color, width=width)
    for y in range(int(y0), int(y1), dash + gap):
        draw.line([(x0, y), (x0, min(y + dash, y1))], fill=color, width=width)
        draw.line([(x1, y), (x1, min(y + dash, y1))], fill=color, width=width)


# ---------------------------------------------------------------------------
# Shared flyer parts
# ---------------------------------------------------------------------------

def _rings(canvas, rings):
    draw = ImageDraw.Draw(canvas)
    for cx, cy, r in rings:
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=_rgb("ring"), width=max(8, int(r * 0.3)))


def _logo(canvas, box):
    """The saved logo plus the firm's tagline under it."""
    x0, y0, x1, y1 = box
    tagline = load_config().get("logo_tagline", "")
    tag_font = _font("medium", 17)
    logo_box = [x0, y0, x1, y1 - (26 if tagline else 0)]
    lx0, _, lx1, ly1 = _paste(canvas, load_asset("logo"), logo_box, "left", "top")
    if tagline:
        draw = ImageDraw.Draw(canvas)
        _text_line(draw, (lx0 + lx1) / 2, ly1 + 8, tagline, tag_font, _rgb("navy"))


def _footer(canvas, spec, values):
    """The contact strip; email/website/phone come from the flyer's
    contact_* fields, falling back to the config's contact block."""
    cfg = load_config()
    style = cfg["footers"][spec["style"]]
    W, H = canvas.size
    top = spec["top"]
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([0, top, W, H], fill=_rgb(style["color"]))
    strip_h = H - top
    icon_size = int(strip_h * 0.46)
    items = [(load_asset(icon_key), values.get(f"contact_{field}") or cfg["contact"][field])
             for icon_key, field in style["items"]]
    margin = 30
    col_w = (W - margin * 2) / len(items)
    size = 30
    while size > 18:
        font = _font("medium", size)
        if all(icon_size + 12 + _width(draw, text, font) <= col_w - 24 for _, text in items):
            break
        size -= 1
    font = _font("medium", size)
    cy = top + strip_h / 2
    for i, (icon, text) in enumerate(items):
        total = icon_size + 12 + _width(draw, text, font)
        x = margin + i * col_w + (col_w - total) / 2
        ic = icon.resize((icon_size, icon_size), Image.LANCZOS)
        canvas.paste(ic, (int(x), int(cy - icon_size / 2)), ic)
        cap = _cap_height(font)
        _draw_text(draw, (x + icon_size + 12, cy + cap / 2), text, font, (255, 255, 255))


def _artwork(canvas, box, artwork, sample):
    """Blends the artwork into the flyer: multiplied over what is already
    drawn (white stays see-through, so the watermark shows around the
    cut-out subject), with feathered edges instead of a hard panel."""
    x0, y0, x1, y1 = [int(v) for v in box]
    w, h = x1 - x0, y1 - y0
    if artwork is not None:
        art = _cover(artwork, w, h)
        mixed = ImageChops.multiply(canvas.crop((x0, y0, x1, y1)), art)
        feather = 26
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rectangle([feather, feather, w - feather, h - feather], fill=255)
        canvas.paste(mixed, (x0, y0), mask.filter(ImageFilter.GaussianBlur(feather / 2)))
        return
    draw = ImageDraw.Draw(canvas)
    # Outline only, so the sample shows the watermark behind the artwork slot.
    _dashed_rect(draw, [x0 + 14, y0 + 14, x1 - 14, y1 - 14], (178, 188, 204))
    if not sample:
        return
    # A simple "picture" glyph and label, like the mockups' placeholder.
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2 - 24
    gw, gh = 96, 72
    gray = (160, 170, 186)
    draw.rounded_rectangle([cx - gw / 2, cy - gh / 2, cx + gw / 2, cy + gh / 2], radius=10, fill=gray)
    draw.polygon([(cx - 36, cy + 26), (cx - 6, cy - 8), (cx + 18, cy + 26)], fill=(232, 236, 242))
    draw.polygon([(cx + 2, cy + 26), (cx + 20, cy + 4), (cx + 38, cy + 26)], fill=(232, 236, 242))
    draw.ellipse([cx + 14, cy - 26, cx + 30, cy - 10], fill=(232, 236, 242))
    label = _font("medium", 28)
    _text_line(draw, cx, cy + gh / 2 + 22, "Artwork generated from your topic", label, (120, 130, 148))


def _qr(canvas, box, url, border_color, sample):
    x0, y0, x1, y1 = box
    draw = ImageDraw.Draw(canvas)
    size = x1 - x0
    draw.rectangle([x0, y0, x1, y1], fill=(255, 255, 255), outline=border_color, width=4)
    inner = size - 12
    if sample or not url:
        _dashed_rect(draw, [x0 + 14, y0 + 14, x1 - 14, y1 - 14], (150, 160, 178), dash=10, gap=8)
        _text_line(draw, (x0 + x1) / 2, (y0 + y1) / 2 - 14, "QR", _font("bold", 30), (110, 120, 140))
        return
    # A 2-module quiet zone plus the 6px white inset and centring slack
    # inside the frame keep ~4 modules of white around the code, while
    # leaving more of the box for the code itself (easier to scan small).
    canvas.paste(make_qr(url, inner, border=2), (x0 + 6, y0 + 6))


def _watermark_word(canvas, spec):
    """A huge faint word behind the header (e.g. TAX), like the reference."""
    draw = ImageDraw.Draw(canvas)
    W = canvas.size[0]
    size = int(spec["cap_height"] / (_cap_height(_font("black", 100)) / 100))
    font = _font("black", size)
    while _width(draw, spec["text"], font) > W * 0.96 and size > 40:
        size -= 4
        font = _font("black", size)
    _text_line(draw, W / 2, spec["top"], spec["text"], font, _rgb("watermark_word"))


def watermark_phrase(template_name, values):
    """The repeated background phrase: the user's text, else a template
    default (Service: the key message's first line; Webinar: its date)."""
    text = values.get("watermark", "").strip()
    if not text and template_name == "service":
        first = next((ln.strip() for ln in values.get("message", "").splitlines() if ln.strip()), "")
        text = first.rstrip(".!")
    if not text and template_name == "webinar":
        try:
            d = date.fromisoformat(values.get("date", ""))
            text = f"{d.strftime('%b')} {d.day} · FREE LIVE WEBINAR"
        except ValueError:
            text = "FREE LIVE WEBINAR"
    return strip_emoji(text or "AG FINTAX").upper()


def _watermark_pattern(canvas, text, top, bottom):
    """The phrase in faint outlined letters, repeated in staggered rows
    across the artwork band."""
    draw = ImageDraw.Draw(canvas)
    font = _font("black", 56)
    step = _width(draw, text + "   ", font)
    color = _rgb("watermark_pattern")
    y, row = top, 0
    while y < bottom:
        x = -(step / 2 if row % 2 else 0)
        while x < canvas.size[0]:
            draw.text((x, y), text, font=font, fill=(255, 255, 255), stroke_width=2, stroke_fill=color)
            x += step
        y += 84
        row += 1


def _artwork_box(layout, top, canvas_w):
    margin = layout["side_margin"]
    return [margin, top, canvas_w - margin, layout["artwork_bottom"]]


# ---------------------------------------------------------------------------
# Date / time row (webinar)
# ---------------------------------------------------------------------------

def _ordinal(n):
    return "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _clock(dt):
    hour = dt.strftime("%I").lstrip("0")
    return f"{hour} {dt.strftime('%p')}" if dt.minute == 0 else f"{hour}:{dt.strftime('%M %p')}"


def format_event_time(date_str, time_str, tz_key):
    """Returns (date_parts, time_text). date_parts is (before, ordinal,
    after) so the ordinal can be drawn as a superscript, e.g. ("Thursday,
    Nov 19", "th", ", 2026"). For a US zone the time is listed in the usual
    US zones (DST-aware), e.g. "9 AM PT | 11 AM CT | 12 PM ET"."""
    cfg = load_config()
    zones = {z["key"]: z["zone"] for z in cfg["timezones"]}
    order = [z["key"] for z in cfg["timezones"]]
    d = date.fromisoformat(date_str)
    start = datetime.combine(d, time.fromisoformat(time_str), tzinfo=ZoneInfo(zones[tz_key]))
    date_parts = (f"{d.strftime('%A')}, {d.strftime('%b')} {d.day}", _ordinal(d.day), f", {d.year}")
    us_row = cfg.get("us_timezone_row", [])
    if tz_key in us_row or (tz_key in zones and zones[tz_key].startswith("America/")):
        keys = sorted(set(us_row) | {tz_key}, key=order.index)
        time_text = " | ".join(f"{_clock(start.astimezone(ZoneInfo(zones[k])))} {k}" for k in keys)
    else:
        time_text = f"{_clock(start)} {tz_key}"
    return date_parts, time_text


def _datetime_row(canvas, top, values, sample):
    draw = ImageDraw.Draw(canvas)
    W = canvas.size[0]
    try:
        date_parts, time_text = format_event_time(values["date"], values["time"], values["timezone"])
        color = _rgb("ink")
    except Exception:
        if not sample:
            raise
        date_parts, time_text = ("Webinar date", "", ""), "Time and time zone"
        color = (130, 138, 155)
    icon_size, gap, sep = 50, 14, 46
    size = 34
    while True:
        font, small = _font("bold", size), _font("bold", int(size * 0.6))
        date_w = _width(draw, date_parts[0], font) + _width(draw, date_parts[1], small) + _width(draw, date_parts[2], font)
        total = icon_size + gap + date_w + sep + icon_size + gap + _width(draw, time_text, font)
        if total <= W - 80 or size <= 22:
            break
        size -= 1
    cap = _cap_height(font)
    baseline = top + (icon_size + cap) / 2
    x = (W - total) / 2
    for icon_key, parts in (("icon_calendar", date_parts), ("icon_clock", (time_text, "", ""))):
        icon = load_asset(icon_key).resize((icon_size, icon_size), Image.LANCZOS)
        canvas.paste(icon, (int(x), int(top)), icon)
        x += icon_size + gap
        _draw_text(draw, (x, baseline), parts[0], font, color)
        x += _width(draw, parts[0], font)
        if parts[1]:
            draw.text((x + 1, baseline - cap * 0.45), parts[1], font=small, fill=color, anchor="ls")
            x += _width(draw, parts[1], small) + 1
        if parts[2]:
            draw.text((x, baseline), parts[2], font=font, fill=color, anchor="ls")
            x += _width(draw, parts[2], font)
        x += sep
    return top + icon_size


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

def _blank(canvas, artwork, sample):
    """Generic: no logo, text, watermark or footer — the generated image
    covers the whole canvas. Without artwork, a placeholder for the sample."""
    W, H = canvas.size
    if artwork is not None:
        canvas.paste(_cover(artwork, W, H), (0, 0))
        return
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([0, 0, W, H], fill=(236, 240, 245))
    _dashed_rect(draw, [28, 28, W - 28, H - 28], (178, 188, 204))
    if not sample:
        return
    cx, cy = W / 2, H / 2 - 40
    gw, gh = 150, 112
    gray = (160, 170, 186)
    draw.rounded_rectangle([cx - gw / 2, cy - gh / 2, cx + gw / 2, cy + gh / 2], radius=14, fill=gray)
    draw.polygon([(cx - 56, cy + 40), (cx - 10, cy - 12), (cx + 28, cy + 40)], fill=(236, 240, 245))
    draw.polygon([(cx + 4, cy + 40), (cx + 32, cy + 6), (cx + 60, cy + 40)], fill=(236, 240, 245))
    draw.ellipse([cx + 22, cy - 40, cx + 46, cy - 16], fill=(236, 240, 245))
    _text_line(draw, cx, cy + gh / 2 + 34, "Your image fills the whole canvas", _font("medium", 34), (110, 120, 140))
    _text_line(draw, cx, cy + gh / 2 + 84, "No logo, text or footer", _font("regular", 28), (130, 138, 155))


def _service(canvas, layout, values, artwork, sample, scale):
    draw = ImageDraw.Draw(canvas)
    W = canvas.size[0]
    _logo(canvas, layout["logo"])

    # QR (top right) with its callout to the left: the first two words on a
    # blue block, the rest as bold navy text — like the reference flyer.
    qx0, qy0, qx1, qy1 = layout["qr"]
    _qr(canvas, layout["qr"], values.get("qr_url"), _rgb("blue"), sample)
    words = values.get("qr_callout", "").upper().split()
    if words:
        lead, rest = (words[:2], words[2:]) if len(words) > 2 else (words, [])
        right = layout["qr_callout_right"]
        font = _font("black", 32)
        rest_lines = _wrap(draw, " ".join(rest), font, 260) if rest else []
        block_h = (_cap_height(font) + 16) + len(rest_lines) * (_cap_height(font) + 12) + 8
        y = (qy0 + qy1) / 2 - block_h / 2
        _, y = _boxed_line(draw, right, y, " ".join(lead), font, (255, 255, 255), _rgb("blue"), align="right",
                           pad_x=10, pad_y=8)
        y += 10
        for line in rest_lines:
            y += _text_line(draw, right, y, line, font, _rgb("navy"), align="right") + 12

    # Headline: each line on its own blue block.
    x0, top, x1, _ = layout["headline"]
    topic = " ".join(values.get("topic", "").upper().split()) or ("YOUR SERVICE TOPIC" if sample else "")
    font, lines = _fit(draw, topic, "black", (x1 - x0) - 60, 3, int(80 * scale), 42)
    y = top
    for line in lines:
        _, y = _boxed_line(draw, W / 2, y, line, font, (255, 255, 255), _rgb("blue"))
        y += 10

    # Key message: first line highlighted in orange, the rest as body copy.
    message_lines = [ln.strip() for ln in values.get("message", "").splitlines() if ln.strip()]
    if message_lines:
        y += 8
        lead_font, lead = _fit(draw, message_lines[0], "bolditalic", x1 - x0, 1, int(42 * scale), 26)
        y += _text_line(draw, W / 2, y, lead[0], lead_font, _rgb("orange")) + 14
        if len(message_lines) > 1:
            body_font, body = _fit(draw, " ".join(message_lines[1:]), "regular", x1 - x0, 2, int(34 * scale), 22)
            for line in body:
                y += _text_line(draw, W / 2, y, line, body_font, _rgb("ink")) + 12
    return _artwork_box(layout, y + 26, W)


def _service_after_artwork(canvas, layout, box, sample):
    draw = ImageDraw.Draw(canvas)
    W = canvas.size[0]
    label = layout.get("approach_label")
    if label:
        font = _font("black", 36)
        _boxed_line(draw, W / 2, box[3] - (_cap_height(font) + 20) / 2, label, font, (255, 255, 255),
                    _rgb("orange"), pad_x=18, pad_y=10)
    approach = layout["approach"]
    items = approach["items"]
    margin = 30
    col_w = (W - margin * 2) / len(items)
    icon_size = 84
    font = _font("bold", 31)
    cy = approach["top"] + icon_size / 2 + 6
    for i, (icon_key, text) in enumerate(items):
        total = icon_size + 14 + _width(draw, text, font)
        x = margin + i * col_w + (col_w - total) / 2
        icon = load_asset(icon_key).resize((icon_size, icon_size), Image.LANCZOS)
        canvas.paste(icon, (int(x), int(cy - icon_size / 2)), icon)
        _draw_text(draw, (x + icon_size + 14, cy + _cap_height(font) / 2), text, font, _rgb("ink"))


def _webinar(canvas, layout, values, artwork, sample, scale):
    draw = ImageDraw.Draw(canvas)
    W = canvas.size[0]
    _logo(canvas, layout["logo"])
    _paste(canvas, load_asset("webinar_badge"), layout["badge"], "right", "top")

    # Title: a leading number is drawn large in orange beside the rest (the
    # reference flyer's "7 | Bookkeeping Mistakes / to Fix Before Year-End");
    # the first text line is orange, the rest navy.
    x0, top, x1, _ = layout["headline"]
    topic = " ".join(values.get("topic", "").split()) or ("Your webinar topic" if sample else "")
    match = re.match(r"^(\d{1,3})\s+(.+)$", topic)
    number, text = (match.group(1), match.group(2)) if match else ("", topic)
    max_w = x1 - x0
    size = int(72 * scale)
    while True:
        font = _font("black", size)
        line_h = int(size * 1.16)
        num_font = num_w = None
        budget = max_w
        if number:
            # The number's cap height spans the text block (2 lines assumed
            # first, then re-checked with the real line count).
            for _ in range(2):
                n_lines = len(_wrap(draw, text, font, budget)) or 1
                block_h = line_h * (n_lines - 1) + _cap_height(font)
                num_font = _font("black", block_h / (_cap_height(font) / font.size))
                num_w = _width(draw, number, num_font)
                budget = max_w - num_w - 24
        lines = _wrap(draw, text, font, budget)
        if (len(lines) <= 3 and all(_width(draw, ln, font) <= budget for ln in lines)) or size <= 38:
            lines = lines[:3]
            break
        size -= 2
    text_w = max((_width(draw, ln, font) for ln in lines), default=0)
    y = top
    if number:
        left = (W - (num_w + 24 + text_w)) / 2
        _text_line(draw, left, y, number, num_font, _rgb("orange"), align="left")
        tx = left + num_w + 24
        for i, line in enumerate(lines):
            _text_line(draw, tx, y + i * line_h, line, font, _rgb("orange") if i == 0 else _rgb("navy"), align="left")
        y += line_h * (len(lines) - 1) + _cap_height(font) + int(size * 0.3)
    else:
        for i, line in enumerate(lines):
            _text_line(draw, W / 2, y, line, font, _rgb("orange") if i == 0 else _rgb("navy"))
            y += line_h
    description = " ".join(values.get("description", "").split())
    if description:
        y += 6
        desc_font, desc = _fit(draw, description, "regular", max_w - 60, 3, int(30 * scale), 20)
        for line in desc:
            y += _text_line(draw, W / 2, y, line, desc_font, _rgb("ink")) + 12
    return _artwork_box(layout, y + 24, W)


def _webinar_after_artwork(canvas, layout, values, sample):
    draw = ImageDraw.Draw(canvas)
    _datetime_row(canvas, layout["datetime_top"], values, sample)

    # Speaker: saved photo and credential badges, name/title as exact text
    # (editable speaker_* fields, falling back to the config's speaker block).
    speaker = dict(load_config()["speaker"])
    speaker["name"] = values.get("speaker_name") or speaker["name"]
    speaker["title"] = values.get("speaker_title") or speaker["title"]
    _paste(canvas, load_asset("speaker_photo"), layout["speaker_photo"], "left", "bottom")
    _, _, _, awards_bottom = _paste(canvas, load_asset("speaker_awards"), layout["speaker_awards"], "left", "top")
    tx = layout["speaker_text_left"]
    y = awards_bottom + 10
    y += _text_line(draw, tx, y, speaker["label"], _font("bold", 26), _rgb("navy"), align="left") + 12
    # Room up to the registration callout; long names/titles shrink to fit.
    text_w = layout["qr_callout_right"] - 300 - (tx + 14)
    name_font, _ = _fit(draw, speaker["name"], "bold", text_w, 1, 31, 18)
    title_font, _ = _fit(draw, speaker["title"], "medium", text_w, 1, 20, 14)
    draw.rectangle([tx, y - 4, tx + 4, y + _cap_height(name_font) + 4], fill=_rgb("orange"))
    y += _text_line(draw, tx + 14, y, speaker["name"], name_font, _rgb("orange"), align="left") + 12
    _text_line(draw, tx, y, speaker["title"], title_font, _rgb("ink"), align="left")

    # Registration QR with its callout: one navy block per word/line.
    qx0, qy0, qx1, qy1 = layout["qr"]
    _qr(canvas, layout["qr"], values.get("qr_url"), _rgb("navy"), sample)
    words = values.get("qr_callout", "").upper().split()
    if words:
        font = _font("black", 42)
        lines = words if len(words) <= 3 else _wrap(draw, " ".join(words), font, 300)[:3]
        while any(_width(draw, ln, font) > 300 for ln in lines) and font.size > 24:
            font = _font("black", font.size - 2)
        box_h = _cap_height(font) + 20
        block_h = len(lines) * (box_h + 8) - 8
        y = (qy0 + qy1) / 2 - block_h / 2
        for line in lines:
            _, y = _boxed_line(draw, layout["qr_callout_right"], y, line, font, (255, 255, 255), _rgb("navy"),
                               align="right", pad_x=12, pad_y=10)
            y += 8


_TOP = {"service": _service, "webinar": _webinar}


def compose_flyer(template_name, values, artwork=None, sample=False):
    """Returns (flyer RGB image, artwork box [x0, y0, x1, y1]). The header
    text is laid out first; if it leaves the artwork less than the
    template's minimum height, the text is redrawn smaller."""
    cfg = load_config()
    template = get_template(template_name)
    layout = template["layout"]
    W, H = cfg["canvas"]["width"], cfg["canvas"]["height"]
    if layout.get("blank"):
        canvas = Image.new("RGB", (W, H), cfg["canvas"]["background"])
        _blank(canvas, artwork, sample)
        return canvas, [0, 0, W, H]
    for scale in (1.0, 0.92, 0.84, 0.76, 0.68):
        canvas = Image.new("RGB", (W, H), cfg["canvas"]["background"])
        _rings(canvas, layout.get("rings", []))
        if layout.get("watermark_word"):
            _watermark_word(canvas, layout["watermark_word"])
        box = _TOP[template_name](canvas, layout, values, artwork, sample, scale)
        if box[3] - box[1] >= layout["artwork_min_height"]:
            break
    _watermark_pattern(canvas, watermark_phrase(template_name, values), box[1] - 6, box[3])
    _artwork(canvas, box, artwork, sample)
    if template_name == "service":
        _service_after_artwork(canvas, layout, box, sample)
    elif template_name == "webinar":
        _webinar_after_artwork(canvas, layout, values, sample)
    _footer(canvas, layout["footer"], values)
    return canvas, box


# ---------------------------------------------------------------------------
# Artwork prompt
# ---------------------------------------------------------------------------

def _campaign_context(template_name, campaign):
    """Generic keeps the existing campaign flow (what the company does,
    event, ad copy) but no brand settings (name, tone, colors), since its
    image is a blank canvas. Service and Webinar are driven by the entered
    topic alone, so the automatic event/category pick doesn't steer them."""
    if template_name != "generic":
        return "AG FinTax, a financial and tax services firm (background only; the topic decides the image)."
    details = campaign.get("company_details") or {}
    from ibex_api.modules.ad_studio.skills.event_selection_skill import GENERIC_EVENT_FALLBACK
    event = (campaign.get("event_context") or "").strip()
    parts = [
        f"What the business does: {details.get('what_they_do', '')}",
        f"Services: {details.get('services', '')}",
        f"Event: {event if event and event != GENERIC_EVENT_FALLBACK else '(none)'}",
        f"Ad copy: {(campaign.get('instagram_copy') or '')[:400]}",
    ]
    return " | ".join(p for p in parts if not p.endswith(": "))


def build_artwork_prompt(template_name, values, campaign, aspect, config):
    """The image-model prompt. Service / Webinar: the middle artwork,
    written by the high-tier text model (prompts/flyer_artwork_prompt.yaml)
    with a plain template fallback, always ending with the white-background
    and no-text rules. Generic (blank canvas): the user's custom image
    prompt exactly as typed, else a picture-only prompt for the whole
    image (prompts/generic_image_prompt.yaml) ending with NO_TEXT_RULE."""
    template = get_template(template_name)
    if template["layout"].get("blank"):
        custom = values.get("image_prompt", "").strip()
        if custom:
            return custom
        return _write_prompt(
            "generic_image_prompt",
            {"template_instructions": template["artwork_instructions"], "topic": values.get("topic", ""),
             "campaign_context": _campaign_context(template_name, campaign or {}), "aspect": f"{aspect:.2f}:1"},
            fallback=f"{template['artwork_instructions']} Illustrate: {values.get('topic', '')}. Bright, high-quality "
                     "commercial photography, portrait composition, main subject centered.",
            rules=[NO_TEXT_RULE], config=config,
        )

    supporting = values.get("message") or values.get("description") or ""
    extra = values.get("instructions", "")
    topic = values.get("topic", "")
    return _write_prompt(
        "flyer_artwork_prompt",
        {"template_label": template["label"], "template_instructions": template["artwork_instructions"],
         "topic": topic, "supporting": " ".join(supporting.split()) or "(none)",
         "extra_instructions": extra or "(none)", "campaign_context": _campaign_context(template_name, campaign or {}),
         "aspect": f"{aspect:.2f}:1"},
        fallback=f"{template['artwork_instructions']} Illustrate: {topic}. {supporting} {extra} "
                 "Bright, clean, professional commercial photography on a light background with navy and orange "
                 "accents, wide landscape composition, main subject centered.",
        rules=[WHITE_BACKGROUND_RULE, NO_TEXT_RULE], config=config,
    )


def _write_prompt(prompt_name, prompt_values, fallback, rules, config):
    """Asks the high-tier text model to write an image prompt from
    prompts/<prompt_name>.yaml (fallback text if it fails), then appends the
    fixed rules and image_config.json's prefix/suffix."""
    from ibex_api.modules.ad_studio.core.agno_models import build_agno_agent
    from ibex_api.modules.ad_studio.core.model_router import generate_text

    system_prompt, user_prompt = render(prompt_name, **prompt_values)
    prompt = ""
    try:
        try:
            agent = build_agno_agent(complexity="high", instructions=system_prompt)
            result = agent.run(user_prompt)
            if str(getattr(result, "status", "")).upper().endswith("ERROR"):
                raise RuntimeError(getattr(result, "content", None) or "Agno run failed")
            prompt = getattr(result, "content", None) or str(result)
        except Exception as e:
            print(f"[flyer] Agno path unavailable ({e}) — using model_router fallback")
            prompt = generate_text(user_prompt, system_prompt, complexity="high")
        prompt = prompt.strip().strip('"').strip("'").strip()
    except Exception as e:
        print(f"[flyer] artwork prompt writer failed ({e}) — using template fallback")
    if not prompt:
        prompt = fallback
    parts = [config.get("prompt_prefix", "").strip(), prompt, *rules, config.get("prompt_suffix", "").strip()]
    return " ".join(p for p in parts if p)
