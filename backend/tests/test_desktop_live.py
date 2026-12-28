"""Opt-in, read-only smoke test of the actual helper process, not AX fixtures."""

import asyncio
import os
import sys

import pytest

from agentos.desktop.helper import HelperAdapter

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("CABEROS_TEST_LIVE_DESKTOP") != "1",
    reason="requires explicit live-desktop opt-in, Finder and macOS TCC grants",
)


async def test_helper_window_capture_preserves_geometry_without_stalling():
    helper = HelperAdapter()
    try:
        observation = await helper.observe(
            app="Finder", window_id=None, max_depth=2, max_elements=16
        )
        assert observation.elements[0].role == "AXWindow"
        capture = await asyncio.wait_for(
            helper.screenshot(window_id=observation.window_id), timeout=10
        )
        is_png = capture.png.startswith(b"\x89PNG\r\n\x1a\n")
        assert is_png
        frame = observation.window_frame
        assert capture.bounds == {
            "x": frame.x,
            "y": frame.y,
            "width": frame.width,
            "height": frame.height,
        }
        assert capture.width > 0 and capture.height > 0
    finally:
        await helper.shutdown()
