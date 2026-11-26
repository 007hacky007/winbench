"""Screenshots and OCR. Windows only, runs on the desktop worker."""

import base64
import io


def _grab(with_origin: bool = False):
    import mss
    from PIL import Image

    with mss.mss() as sct:
        mon = sct.monitors[1]
        shot = sct.grab(mon)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    if with_origin:
        return img, (int(mon["left"]), int(mon["top"]))
    return img


PALETTE = [(230, 25, 75), (60, 140, 60), (0, 110, 220), (220, 120, 0), (145, 30, 180), (0, 150, 150), (200, 0, 140)]


def annotate(img, boxes, origin=(0, 0)):
    """Draw each (id, (l, t, r, b)) box in screen coordinates on img, with its id in a filled tag above the box
    (inside it when there is no room above)."""
    from PIL import ImageDraw, ImageFont

    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 12)
    except OSError:
        font = ImageFont.load_default()
    ox, oy = origin
    for i, (label, (l, t, r, b)) in enumerate(boxes):
        color = PALETTE[i % len(PALETTE)]
        l, t, r, b = l - ox, t - oy, r - ox, b - oy
        draw.rectangle((l, t, r - 1, b - 1), outline=color, width=2)
        tl, tt, tr, tb = draw.textbbox((0, 0), label, font=font)
        tw, th = tr - tl + 4, tb - tt + 2
        ty = t - th if t - th >= 0 else t
        draw.rectangle((l, ty, l + tw, ty + th), fill=color)
        draw.text((l + 2 - tl, ty + 1 - tt), label, fill=(255, 255, 255), font=font)
    return img


def _png_bytes(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=6)
    return buf.getvalue()


def screenshot(annotate_ids: bool = False) -> dict:
    img, origin = _grab(with_origin=True)
    out = {}
    if annotate_ids:
        from . import uia

        boxes = uia.annotation_boxes()
        annotate(img, boxes, origin)
        out["annotated"] = len(boxes)
    out.update(png_b64=base64.b64encode(_png_bytes(img)).decode("ascii"), width=img.width, height=img.height)
    return out


async def _ocr_async(png: bytes) -> list[dict]:
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapDecoder, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream.get_output_stream_at(0))
    writer.write_bytes(png)
    await writer.store_async()
    await writer.flush_async()
    writer.detach_stream()
    stream.seek(0)
    decoder = await BitmapDecoder.create_async(stream)
    bmp = await decoder.get_software_bitmap_async()
    if bmp.bitmap_pixel_format != BitmapPixelFormat.BGRA8 or bmp.bitmap_alpha_mode == BitmapAlphaMode.STRAIGHT:
        bmp = SoftwareBitmap.convert(bmp, BitmapPixelFormat.BGRA8, BitmapAlphaMode.PREMULTIPLIED)
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError("OCR unavailable: no OCR language pack for the user profile languages")
    result = await engine.recognize_async(bmp)
    lines = []
    for line in result.lines:
        words = list(line.words)
        if not words:
            continue
        x0 = min(w.bounding_rect.x for w in words)
        y0 = min(w.bounding_rect.y for w in words)
        x1 = max(w.bounding_rect.x + w.bounding_rect.width for w in words)
        y1 = max(w.bounding_rect.y + w.bounding_rect.height for w in words)
        lines.append({"text": line.text, "x0": int(x0), "y0": int(y0), "x1": int(x1), "y1": int(y1)})
    return lines


OCR_MAX_DIM = 2600  # OcrEngine.MaxImageDimension


def _ocr_scale(width: int, height: int) -> int:
    """Upscale factor for OCR: small UI text is recognised far better at 2x, within the engine's size limit."""
    return 2 if max(width, height) * 2 <= OCR_MAX_DIM else 1


def ocr(region: list[int] | None = None) -> list[dict]:
    import asyncio

    from PIL import Image

    img = _grab()
    ox = oy = 0
    if region:
        if len(region) != 4:
            raise ValueError("region must be [left, top, right, bottom]")
        l, t, r, b = (int(v) for v in region)
        img = img.crop((l, t, r, b))
        ox, oy = l, t
    scale = _ocr_scale(img.width, img.height)
    if scale != 1:
        img = img.resize((img.width * scale, img.height * scale), Image.LANCZOS)
    try:
        raw = asyncio.run(_ocr_async(_png_bytes(img)))
    except ImportError as e:
        raise RuntimeError(f"OCR unavailable: {e}") from None
    out = []
    for ln in sorted(raw, key=lambda d: (d["y0"], d["x0"])):
        x0, y0, x1, y1 = (v // scale for v in (ln["x0"], ln["y0"], ln["x1"], ln["y1"]))
        w, h = x1 - x0, y1 - y0
        out.append({"text": ln["text"], "x": ox + x0 + w // 2, "y": oy + y0 + h // 2, "w": w, "h": h})
    return out
