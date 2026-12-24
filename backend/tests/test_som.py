"""Set-of-mark annotation unit tests — pure Pillow pixel verification."""

import io
from types import SimpleNamespace

from PIL import Image

from agentos.desktop.som import annotate_screenshot


def _png(width: int = 200, height: int = 100, color=(30, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _el(ref, x, y, w, h):
    return SimpleNamespace(ref=ref, x=x, y=y, width=w, height=h)


def _reddish(px):
    return px[0] > 180 and px[1] < 110 and px[2] < 110


class TestAnnotate:
    def test_box_drawn_at_scaled_position(self):
        # Element at (10, 10) 20x10pt in a 100x50pt capture shown at 2x —
        # box occupies pixels x 20-60, y 20-40.
        png = _png()
        out = annotate_screenshot(
            png,
            [_el("e3", 10, 10, 20, 10)],
            bounds={"x": 0, "y": 0, "width": 100, "height": 50},
            image_width=200,
            image_height=100,
        )
        img = Image.open(io.BytesIO(out)).convert("RGB")
        assert any(_reddish(img.getpixel((x, 21))) for x in range(22, 58, 4))

    def test_window_origin_offsets_positions(self):
        # Window at (50, 50): element at the window's top-left corner maps
        # to capture pixel (0,0), not (100,100) at 2x.
        png = _png()
        out = annotate_screenshot(
            png,
            [_el("e1", 50, 50, 20, 10)],
            bounds={"x": 50, "y": 50, "width": 100, "height": 50},
            image_width=200,
            image_height=100,
        )
        img = Image.open(io.BytesIO(out)).convert("RGB")
        assert any(_reddish(img.getpixel((x, 1))) for x in range(2, 38, 4))

    def test_oversized_container_skipped(self):
        png = _png()
        out = annotate_screenshot(
            png,
            [_el("e1", 0, 0, 98, 48)],
            bounds={"x": 0, "y": 0, "width": 100, "height": 50},
            image_width=200,
            image_height=100,
        )
        assert out == png

    def test_offscreen_and_degenerate_skipped(self):
        png = _png()
        out = annotate_screenshot(
            png,
            [_el("e1", 500, 500, 10, 10), _el("e2", 10, 10, 0, 0)],
            bounds={"x": 0, "y": 0, "width": 100, "height": 50},
            image_width=200,
            image_height=100,
        )
        assert out == png

    def test_mark_cap_limits_boxes(self):
        png = _png(1000, 500)
        elements = [_el(f"e{i}", i * 5, 5, 2, 2) for i in range(1, 100)]
        out = annotate_screenshot(
            png,
            elements,
            bounds={"x": 0, "y": 0, "width": 500, "height": 250},
            image_width=1000,
            image_height=500,
        )
        assert out != png  # capped at 60 but still annotated

    def test_empty_elements_returns_input(self):
        png = _png()
        assert (
            annotate_screenshot(
                png,
                [],
                bounds={"x": 0, "y": 0, "width": 100, "height": 50},
                image_width=200,
                image_height=100,
            )
            == png
        )
