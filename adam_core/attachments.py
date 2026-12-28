"""Image attachment support with honest model capability checks.

Images are never silently dropped or faked: if the selected engine/model has no
verified vision support, callers get a clear explanation. When vision support
is available, images are validated, resized/compressed locally (Pillow if
installed) and encoded as OpenAI-compatible image content parts.
"""
import base64
import io
import os
from pathlib import Path

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
MAX_IMAGE_BYTES = 15_000_000
MAX_IMAGE_SIDE = 1280
MIN_IMAGE_SIDE = 32


class ImageError(ValueError):
    pass


def _pillow():
    try:
        from PIL import Image
        return Image
    except Exception:
        return None


def validate_image(path):
    """Check that a file is a readable image. Returns basic metadata."""
    p = Path(path)
    if not p.is_file():
        raise ImageError("Image file not found.")
    if p.suffix.lower() not in IMAGE_EXT:
        raise ImageError("Unsupported image type. Use PNG, JPEG, WebP, BMP or GIF.")
    size = p.stat().st_size
    if size <= 0:
        raise ImageError("Image file is empty.")
    if size > MAX_IMAGE_BYTES:
        raise ImageError(f"Image is too large ({size / 1_000_000:.1f} MB). Limit is 15 MB.")
    Image = _pillow()
    if Image is not None:
        try:
            with Image.open(p) as im:
                im.verify()
            with Image.open(p) as im:
                w, h = im.size
                fmt = im.format
        except Exception as exc:
            raise ImageError(f"Cannot read image: {exc}") from exc
    else:
        head = p.read_bytes()[:32]
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            w = int.from_bytes(head[16:20], "big")
            h = int.from_bytes(head[20:24], "big")
            fmt = "PNG"
        elif head[:2] == b"\xff\xd8":
            fmt, w, h = "JPEG", 0, 0
        else:
            raise ImageError("Reading this image type needs Pillow. Use PNG, JPEG or install Pillow.")
    if w and h and (w < MIN_IMAGE_SIDE or h < MIN_IMAGE_SIDE):
        raise ImageError(f"Image is too small ({w}x{h}). Minimum is {MIN_IMAGE_SIDE}x{MIN_IMAGE_SIDE}.")
    return {"name": p.name, "path": str(p), "bytes": size, "width": w, "height": h,
            "format": (fmt or p.suffix.lstrip(".")).lower(), "ext": p.suffix.lower()}


def prepare_image(path, *, max_side=MAX_IMAGE_SIDE, quality=82):
    """Return a memory-efficient JPEG copy for model input plus preview metadata.

    Does not modify the original file. Uses Pillow when available; otherwise
    small PNG/JPEG files are read unchanged.
    """
    info = validate_image(path)
    p = Path(path)
    Image = _pillow()
    out_bytes, width, height, mime = None, info["width"], info["height"], None
    if Image is not None:
        try:
            with Image.open(p) as im:
                im = im.convert("RGB")
                if max(im.size) > max_side:
                    im.thumbnail((max_side, max_side), Image.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=int(quality), optimize=True)
                out_bytes = buf.getvalue()
                width, height = im.size
                mime = "image/jpeg"
        except Exception as exc:
            raise ImageError(f"Could not prepare image: {exc}") from exc
    else:
        if info["bytes"] > 4_000_000:
            raise ImageError("Image needs resizing but Pillow is not installed. Install Pillow or use a smaller image.")
        out_bytes = p.read_bytes()
        mime = "image/png" if info["format"] == "png" else "image/jpeg"
    b64 = base64.b64encode(out_bytes).decode("ascii")
    return {"name": info["name"], "path": str(p), "bytes": len(out_bytes),
            "original_bytes": info["bytes"], "width": width, "height": height,
            "mime": mime, "data_b64": b64, "preview_path": str(p)}


def make_thumbnail(path, size=48):
    """Small base64 PNG preview for chips (requires Pillow). Returns None if unavailable."""
    Image = _pillow()
    if Image is None:
        return None
    try:
        import tkinter as tk
        with Image.open(path) as im:
            im = im.convert("RGB")
            im.thumbnail((size, size), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            data = base64.b64encode(buf.getvalue()).decode("ascii")
        return data
    except Exception:
        return None


def vision_capability(engine, settings=None, model_info=None):
    """Honest check for vision input support.

    No model is assumed to support images. A model is only treated as vision
    capable when its reported name/id clearly says so (for example "VL" or
    "vision"), or when the caller supplies verified model_info with
    {"vision": True}. Current default models (Qwen3.5 4B text, ORACLE default)
    are not verified vision models, so image attachments are refused clearly.
    """
    engine = "ORACLE" if engine == "ORACLE" else "ADAM"
    if isinstance(model_info, dict) and model_info.get("vision") is True:
        return {"supported": True, "reason": "Model reports verified vision support."}
    text = ""
    if isinstance(model_info, dict):
        text = " ".join(str(model_info.get(k, "")) for k in ("id", "name", "model", "type")).lower()
    markers = ("vision", "-vl", "_vl", "vl-", "llava", "qwen2-vl", "qwen2.5-vl", "qwen3-vl", "qwen3.5-vl",
               "gemma3", "pixtral", "internvl", "minicpm-v")
    if text and any(m in text for m in markers):
        return {"supported": True, "reason": "Model name indicates vision support."}
    other = "ORACLE" if engine == "ADAM" else "ADAM"
    return {"supported": False,
            "reason": (f"The selected {engine} model has no verified image input support. "
                       f"No image was sent or analyzed. You can attach text/documents instead, or "
                       f"configure a vision-capable model on {other} and select it.")}


def image_content_parts(text, images):
    """Build OpenAI-compatible multimodal content for a vision-capable engine.

    images: list of prepared image dicts from prepare_image().
    """
    parts = [{"type": "text", "text": text or ""}]
    for img in images:
        parts.append({"type": "image_url", "image_url": {"url": f"data:{img['mime']};base64,{img['data_b64']}"}})
    return parts
