"""Share cards. When someone posts a yousnr.com/ID link on X, Discord, iMessage, WhatsApp or Slack, the preview
shows the video's "In their words" excerpt, typeset like the page, instead of YouTube's thumbnail.

Each card is docs/ID/card.png (1200x630, the size every site's large preview uses), made with Pillow from the
fonts in fonts/ (Source Serif italic for the words, Roboto like the site). The card remembers what it was made
from, so it's only redrawn when the excerpt, title or channel change; the page links it with ?v=that, so sites
that cache previews pick up a new one.
"""
import hashlib
import io
import json
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FONTS = ROOT / "fonts"
W, H = 1200, 630
VERSION = 1
KEY = "yousnr-card"

INK, MUTE, LINE, BG = (15, 15, 15), (96, 96, 96), (229, 229, 229), (255, 255, 255)
LEFT, RIGHT, TOP = 96, 1104, 92               # the quote's box; the bar sits left of it like the page's
QUOTE_BOTTOM = 468                            # the title and channel go below
SIZES = range(60, 29, -2)                     # quote sizes to try, biggest first (30px still reads on a phone)


def _font(name, size):
    from PIL import ImageFont
    return ImageFont.truetype(str(FONTS / name), size)


def _clean(s):
    """Drop emoji and other symbols the fonts can't draw (they'd show as boxes)."""
    s = "".join(ch for ch in s if unicodedata.category(ch) not in ("So", "Sk", "Cs", "Co", "Cn", "Cf")
                and not 0xFE00 <= ord(ch) <= 0xFE0F)
    return " ".join(s.split())


def key(title, channel, frags):
    raw = json.dumps([VERSION, title, channel, [f["text"] for f in frags]], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def path(docs, vid):
    return Path(docs) / vid / "card.png"


def current(docs, vid):
    """The key of the card on disk (what it was made from), or None."""
    p = path(docs, vid)
    if not p.exists():
        return None
    try:
        from PIL import Image
        with Image.open(p) as im:
            return im.text.get(KEY)
    except Exception:
        return None


def _layout(words, font, gapfont, width):
    """Wrap tokens ((text, is_gap)) into lines that fit width. Returns lines of [(x, text, is_gap)]."""
    space = font.getlength(" ")
    lines, line, x = [], [], 0.0
    for text, gap in words:
        f = gapfont if gap else font
        w = f.getlength(text)
        if line and x + space + w > width and not gap:   # a "…" stays with the word before it
            lines.append(line)
            line, x = [], 0.0
        if line:
            x += space
        line.append((x, text, gap))
        x += w
    if line:
        lines.append(line)
    return lines


def _fit(frags):
    """The biggest size the quote fits at. If even the smallest is too big, the last fragments go (and the quote
    ends in "…"). Returns (size, lines, line_height, shown fragment count)."""
    for keep in range(len(frags), 0, -1):
        tokens = []
        for k, f in enumerate(frags[:keep]):
            if k:
                tokens.append(("…", True))
            tokens += [(w, False) for w in f.split()]
        if keep < len(frags):
            tokens.append(("…", True))
        for size in SIZES:
            font, gapfont = _font("SourceSerifPro-It.ttf", size), _font("Roboto-Regular.ttf", round(size * .8))
            lh = round(size * 1.32)
            lines = _layout(tokens, font, gapfont, RIGHT - LEFT)
            if len(lines) * lh <= QUOTE_BOTTOM - TOP - 40:
                return size, lines, lh, keep
    return SIZES[-1], [], 0, 0


def _ellipsize(draw, text, font, width):
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text.rstrip(" ,.;:-") + "…"


def render(title, channel, frags):
    """The card as PNG bytes. frags: the excerpt's fragment texts, in order."""
    from PIL import Image, ImageDraw
    frags = [t for t in (_clean(f) for f in frags) if t]
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    label = _font("Roboto-Bold.ttf", 20)
    d.text((LEFT, TOP - 46), " ".join("IN THEIR WORDS"), font=label, fill=MUTE)   # spaced capitals, like the page

    size, lines, lh, _ = _fit(frags)
    font, gapfont = _font("SourceSerifPro-It.ttf", size), _font("Roboto-Regular.ttf", round(size * .8))
    block = len(lines) * lh
    y0 = TOP + max(0, (QUOTE_BOTTOM - TOP - 40 - block) // 2)               # centred in its space
    d.rectangle([LEFT - 36, y0 + round(lh * .12), LEFT - 30, y0 + block - round(lh * .12)], fill=INK)
    for n, line in enumerate(lines):
        y = y0 + n * lh
        for x, text, gap in line:
            if gap:                                                          # the "…" between fragments, in grey
                d.text((LEFT + x, y + round(size * .22)), text, font=gapfont, fill=MUTE)
            else:
                d.text((LEFT + x, y), text, font=font, fill=INK)

    d.line([(LEFT - 36, QUOTE_BOTTOM), (RIGHT, QUOTE_BOTTOM)], fill=LINE, width=2)
    you, snr = _font("Roboto-Regular.ttf", 34), _font("Roboto-Bold.ttf", 34)
    bw = d.textlength("You", font=you) + d.textlength("SNR", font=snr)
    d.text((RIGHT - bw, QUOTE_BOTTOM + 40), "You", font=you, fill=INK)
    d.text((RIGHT - bw + d.textlength("You", font=you), QUOTE_BOTTOM + 40), "SNR", font=snr, fill=INK)
    sub = _font("Roboto-Regular.ttf", 22)
    d.text((RIGHT - d.textlength("transcript", font=sub), QUOTE_BOTTOM + 86), "transcript", font=sub, fill=MUTE)

    tf, cf = _font("Roboto-Bold.ttf", 34), _font("Roboto-Regular.ttf", 26)
    room = RIGHT - bw - 48 - (LEFT - 36)
    d.text((LEFT - 36, QUOTE_BOTTOM + 36), _ellipsize(d, _clean(title), tf, room), font=tf, fill=INK)
    if channel:
        d.text((LEFT - 36, QUOTE_BOTTOM + 86), _ellipsize(d, _clean(channel), cf, room), font=cf, fill=MUTE)

    from PIL.PngImagePlugin import PngInfo
    meta = PngInfo()
    meta.add_text(KEY, key(title, channel, [{"text": f} for f in frags]))
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True, pnginfo=meta)
    return out.getvalue()


def ensure(docs, vid, title, channel, frags):
    """Make (or remake, or remove) the video's card so it matches its excerpt. frags: [{"text": ...}, ...].
    Returns the card's key, or None when there's no card."""
    p = path(docs, vid)
    if not frags:
        if p.exists():
            p.unlink()                                       # no excerpt any more: back to YouTube's thumbnail
        return None
    k = key(title, channel, [{"text": t} for t in (_clean(f["text"]) for f in frags) if t])
    if current(docs, vid) == k:
        return k
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(render(title, channel, [f["text"] for f in frags]))
    return k
