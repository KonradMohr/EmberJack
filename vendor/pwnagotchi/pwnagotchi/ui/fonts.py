import os
from PIL import ImageFont

# should not be changed
FONT_NAME = 'DejaVuSansMono'

# can be changed
STATUS_FONT_NAME = None
SIZE_OFFSET = 0

Bold = None
BoldSmall = None
BoldBig = None
Medium = None
Small = None
Huge = None

_FONT_SEARCH_DIRS = (
    "/usr/share/fonts/truetype/dejavu",
    "/usr/share/fonts/TTF",
    "/usr/share/fonts/dejavu",
    "/usr/share/fonts/dejavu-sans-mono-fonts",
    "/usr/local/share/fonts",
)


def _load_font(name, size):
    sz = max(6, int(size))
    candidates = [name]
    if not str(name).endswith((".ttf", ".otf")):
        base = f"{name}.ttf"
        for d in _FONT_SEARCH_DIRS:
            candidates.append(os.path.join(d, base))
        if "Bold" in str(name):
            for d in _FONT_SEARCH_DIRS:
                candidates.append(os.path.join(d, "DejaVuSansMono-Bold.ttf"))
                candidates.append(os.path.join(d, "DejaVuSans-Bold.ttf"))
        else:
            for d in _FONT_SEARCH_DIRS:
                candidates.append(os.path.join(d, "DejaVuSansMono.ttf"))
                candidates.append(os.path.join(d, "DejaVuSans.ttf"))
    for cand in candidates:
        try:
            return ImageFont.truetype(cand, sz)
        except Exception:
            continue
    return ImageFont.load_default()


def init(config):
    global STATUS_FONT_NAME, SIZE_OFFSET
    STATUS_FONT_NAME = config['ui']['font']['name']
    SIZE_OFFSET = config['ui']['font']['size_offset']
    setup(10, 8, 10, 25, 25, 9)


def status_font(old_font):
    global STATUS_FONT_NAME, SIZE_OFFSET
    base_sz = getattr(old_font, "size", 10)
    return _load_font(STATUS_FONT_NAME or FONT_NAME, base_sz + SIZE_OFFSET)


def setup(bold, bold_small, medium, huge, bold_big, small):
    global Bold, BoldSmall, Medium, Huge, BoldBig, Small, FONT_NAME

    Small = _load_font(FONT_NAME, small)
    Medium = _load_font(FONT_NAME, medium)
    BoldSmall = _load_font("%s-Bold" % FONT_NAME, bold_small)
    Bold = _load_font("%s-Bold" % FONT_NAME, bold)
    BoldBig = _load_font("%s-Bold" % FONT_NAME, bold_big)
    Huge = _load_font("%s-Bold" % FONT_NAME, huge)
