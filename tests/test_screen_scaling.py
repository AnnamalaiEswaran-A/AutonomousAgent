"""Tests for screen coordinate mapping and scaling."""

from desktop_agent.perception.screen import ScreenCapture


def test_to_native_coords_image_space():
    cap = ScreenCapture(
        image_bytes=b"",
        raw_hash="abc",
        image_width=1280,
        image_height=720,
        native_width=2560,
        native_height=1440,
        origin_x=0,
        origin_y=0,
    )
    assert cap.to_native_coords(640, 360) == (1280, 720)
    assert cap.to_native_coords(0, 0) == (0, 0)
    assert cap.to_native_coords(2000, 2000) == (2559, 1439)


def test_to_native_coords_multi_monitor_offset():
    cap = ScreenCapture(
        image_bytes=b"",
        raw_hash="def",
        image_width=960,
        image_height=540,
        native_width=1920,
        native_height=1080,
        origin_x=1920,
        origin_y=100,
    )
    assert cap.to_native_coords(480, 270) == (1920 + 960, 100 + 540)
    assert cap.to_native_coords(500, 500, normalized=True) == (1920 + 960, 100 + 540)
