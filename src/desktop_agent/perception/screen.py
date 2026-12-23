"""DPI-aware screen capture, coordinate mapping, and Set-of-Mark annotations."""

from __future__ import annotations

import hashlib
import io
import sys
from dataclasses import dataclass
from typing import Iterable, Optional

import mss
from mss.exception import ScreenShotError
from PIL import Image, ImageDraw, ImageFont, ImageGrab

from desktop_agent.perception import windows
from desktop_agent.perception.uia import UIElement


@dataclass
class ScreenCapture:
    """Captured monitor image plus coordinate mapping back to native desktop pixels."""

    image_bytes: bytes
    raw_hash: str
    image_width: int
    image_height: int
    native_width: int
    native_height: int
    origin_x: int
    origin_y: int

    @property
    def scale_x(self) -> float:
        return self.native_width / max(1, self.image_width)

    @property
    def scale_y(self) -> float:
        return self.native_height / max(1, self.image_height)

    def to_native_coords(self, x: float, y: float, normalized: bool = False) -> tuple[int, int]:
        """Convert image-space (or 0..1000 normalized) coordinates into physical screen pixels."""
        if normalized:
            nx = self.origin_x + (x / 1000.0) * self.native_width
            ny = self.origin_y + (y / 1000.0) * self.native_height
        else:
            nx = self.origin_x + x * self.scale_x
            ny = self.origin_y + y * self.scale_y
        clamped_x = max(self.origin_x, min(self.origin_x + self.native_width - 1, int(round(nx))))
        clamped_y = max(self.origin_y, min(self.origin_y + self.native_height - 1, int(round(ny))))
        return clamped_x, clamped_y


def _draw_grid(img: Image.Image, step: int = 160) -> None:
    draw = ImageDraw.Draw(img)
    w, h = img.size
    font = ImageFont.load_default()
    for x in range(step, w, step):
        draw.line([(x, 0), (x, h)], fill=(255, 80, 80), width=1)
        draw.text((x + 3, 4), str(x), fill=(255, 255, 0), font=font)
    for y in range(step, h, step):
        draw.line([(0, y), (w, y)], fill=(255, 80, 80), width=1)
        draw.text((4, y + 3), str(y), fill=(255, 255, 0), font=font)


def _draw_som_boxes(
    img: Image.Image,
    elements: Iterable[UIElement],
    origin_x: int,
    origin_y: int,
    scale_x: float,
    scale_y: float,
) -> None:
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    w, h = img.size
    for el in elements:
        l, t, r, b = el.rect
        il = int((l - origin_x) / scale_x)
        it = int((t - origin_y) / scale_y)
        ir = int((r - origin_x) / scale_x)
        ib = int((b - origin_y) / scale_y)
        if ir <= 0 or ib <= 0 or il >= w or it >= h:
            continue
        il = max(0, il)
        it = max(0, it)
        ir = min(w - 1, ir)
        ib = min(h - 1, ib)
        if ir - il < 4 or ib - it < 4:
            continue
        draw.rectangle([il, it, ir, ib], outline=(0, 210, 120), width=2)
        tag = str(el.id)
        tag_w = max(14, 7 * len(tag) + 6)
        tag_y = max(0, it - 13)
        draw.rectangle([il, tag_y, il + tag_w, tag_y + 13], fill=(0, 160, 90))
        draw.text((il + 3, tag_y + 1), tag, fill=(255, 255, 255), font=font)


def capture_screen(
    monitor_index: int = 1,
    max_width: int = 1280,
    jpeg_quality: int = 82,
    draw_grid: bool = False,
    som_elements: Optional[list[UIElement]] = None,
    display: Optional[str] = None,
) -> ScreenCapture:
    """Capture the target monitor, compute hash, annotate optionally, and encode as JPEG."""
    origin_x, origin_y = 0, 0
    disp = display or windows.get_x_display()
    try:
        ctx_mgr = mss.mss(display=disp) if (disp and sys.platform != "win32") else mss.mss()
        with ctx_mgr as sct:
            monitors = sct.monitors
            idx = monitor_index if 0 <= monitor_index < len(monitors) else 1
            mon = monitors[idx]
            origin_x, origin_y = int(mon["left"]), int(mon["top"])
            shot = sct.grab(mon)
            img = Image.frombytes("RGB", shot.size, shot.rgb)
    except Exception as mss_exc:
        if sys.platform != "win32":
            raise RuntimeError(f"Linux X11 screen capture failed (DISPLAY={disp!r}): {mss_exc}") from mss_exc
        try:
            img = ImageGrab.grab().convert("RGB")
        except Exception as exc:
            raise RuntimeError(
                "Screen capture failed (Windows session may be locked or on a secure desktop): "
                f"{exc}"
            ) from exc

    native_w, native_h = img.size

    if native_w > max_width:
        ratio = max_width / float(native_w)
        target_w = max_width
        target_h = max(1, int(round(native_h * ratio)))
        resized = img.resize((target_w, target_h), Image.Resampling.LANCZOS)
    else:
        target_w, target_h = native_w, native_h
        resized = img

    # Hash clean resized pixels before drawing overlays so loop detection stays accurate
    raw_hash = hashlib.sha256(resized.tobytes()).hexdigest()[:16]

    annotated = resized.copy()
    scale_x = native_w / max(1, target_w)
    scale_y = native_h / max(1, target_h)
    if draw_grid:
        _draw_grid(annotated)
    if som_elements:
        _draw_som_boxes(annotated, som_elements, origin_x, origin_y, scale_x, scale_y)

    buf = io.BytesIO()
    annotated.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return ScreenCapture(
        image_bytes=buf.getvalue(),
        raw_hash=raw_hash,
        image_width=target_w,
        image_height=target_h,
        native_width=native_w,
        native_height=native_h,
        origin_x=origin_x,
        origin_y=origin_y,
    )
