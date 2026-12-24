"""Set-of-mark screenshot annotation (v0.2.10/W7).

Vision models are weak at emitting precise pixel coordinates but strong
at reading labels — so captures sent to the model carry numbered boxes at
each known accessibility element's position. Box N corresponds to element
ref ``eN`` in the observation tree: the image becomes self-labeling and
the model never has to guess which visual control a ref names. Element
geometry arrives in desktop points and is mapped into screenshot pixels
with the same scale math coordinate conversion uses.
"""

from __future__ import annotations

import io
from typing import Any

from PIL import Image, ImageDraw, ImageFont

_MAX_MARKS = 60
# Elements covering nearly the whole capture are containers, not targets —
# boxing them adds noise without orientation value.
_MAX_AREA_FRACTION = 0.85
_BOX_COLOR = (255, 59, 48)  # high-contrast red readable on light and dark UI
_LABEL_BG = (255, 59, 48)
_LABEL_FG = (255, 255, 255)


def _ref_number(ref: str) -> str | None:
    digits = ref.lstrip("eE")
    return digits if digits.isdigit() else None


def annotate_screenshot(
    png: bytes,
    elements: list[Any],
    *,
    bounds: dict[str, float],
    image_width: int,
    image_height: int,
    max_marks: int = _MAX_MARKS,
) -> bytes:
    """Draw numbered boxes at element positions and return new PNG bytes.

    ``bounds`` is the capture region in desktop points (window bounds for
    window scope). Elements outside the frame, with degenerate geometry,
    or covering nearly the whole capture are skipped. Returns the input
    bytes unchanged when there is nothing useful to draw.
    """
    if not elements or image_width <= 0 or image_height <= 0:
        return png
    bw = bounds.get("width", 0.0)
    bh = bounds.get("height", 0.0)
    if bw <= 0 or bh <= 0:
        return png
    scale_x = image_width / bw
    scale_y = image_height / bh
    origin_x = bounds.get("x", 0.0)
    origin_y = bounds.get("y", 0.0)
    frame_area = image_width * image_height

    # Layout pass first — pure math, no image decoding. If nothing is
    # drawable the input bytes survive untouched.
    layout: list[tuple[str, float, float, float, float]] = []
    for el in elements:
        if len(layout) >= max_marks:
            break
        number = _ref_number(getattr(el, "ref", ""))
        if number is None:
            continue
        ex, ey = getattr(el, "x", 0.0), getattr(el, "y", 0.0)
        ew, eh = getattr(el, "width", 0.0), getattr(el, "height", 0.0)
        if ew <= 0 or eh <= 0:
            continue
        x0 = (ex - origin_x) * scale_x
        y0 = (ey - origin_y) * scale_y
        x1 = x0 + ew * scale_x
        y1 = y0 + eh * scale_y
        if x1 < 0 or y1 < 0 or x0 >= image_width or y0 >= image_height:
            continue
        if (x1 - x0) * (y1 - y0) > frame_area * _MAX_AREA_FRACTION:
            continue
        box = (
            number,
            max(0.0, x0),
            max(0.0, y0),
            min(float(image_width), x1),
            min(float(image_height), y1),
        )
        layout.append(box)
    if not layout:
        return png

    # Annotation is an enhancement, never a reason to lose the capture —
    # any decode/draw failure returns the original bytes.
    try:
        image = Image.open(io.BytesIO(png)).convert("RGB")
        if image.size != (image_width, image_height):
            image = image.resize((image_width, image_height))
        draw = ImageDraw.Draw(image)
        try:
            font = ImageFont.load_default(size=max(14, image_height // 60))
        except TypeError:  # very old Pillow — fixed-size bitmap font
            font = ImageFont.load_default()
        width_px = max(2, image_width // 900)
        for number, x0c, y0c, x1c, y1c in layout:
            draw.rectangle([x0c, y0c, x1c, y1c], outline=_BOX_COLOR, width=width_px)
            tw = draw.textlength(number, font=font)
            th = font.size if hasattr(font, "size") and font.size else 12
            pad = max(2, width_px)
            lx = x0c
            ly = y0c - th - 2 * pad
            if ly < 0:  # no room above — drop the label inside the box
                ly = y0c
            draw.rectangle([lx, ly, lx + tw + 2 * pad, ly + th + 2 * pad], fill=_LABEL_BG)
            draw.text((lx + pad, ly + pad), number, fill=_LABEL_FG, font=font)
        out = io.BytesIO()
        image.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        return png
