"""Image asset storage (content-addressed files) and thumbnails."""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

from PIL import Image, ImageOps

from .config import Settings
from .db import Store

ALLOWED_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}
REFERENCE_MAX_EDGE = 4096


class AssetError(ValueError):
    pass


def asset_path(settings: Settings, asset_id: str) -> Path:
    return settings.assets_dir / asset_id


def save_image_bytes(settings: Settings, store: Store, data: bytes, *, limit: bool = True) -> dict:
    """Validate and store an image; identical bytes map to the same asset id."""
    if not data:
        raise AssetError("空文件")
    if limit and len(data) > settings.max_upload_bytes:  # uploads are capped; results we make ourselves are not
        raise AssetError("图片太大")
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            img.verify()
        with Image.open(io.BytesIO(data)) as img:
            w, h = img.size
    except Exception as exc:
        raise AssetError("不是有效的图片") from exc
    if fmt not in ALLOWED_FORMATS:
        raise AssetError(f"不支持的图片格式：{fmt or '未知'}")
    asset_id = hashlib.sha1(data).hexdigest()
    path = asset_path(settings, asset_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)
    store.put_asset(asset_id, ALLOWED_FORMATS[fmt], w, h, len(data))
    return {"id": asset_id, "w": w, "h": h, "mime": ALLOWED_FORMATS[fmt]}


def gateway_reference_bytes(path: Path) -> bytes:
    """Encode a still reference for the gateway while keeping the board's original asset."""
    try:
        with Image.open(path) as source:
            orientation = source.getexif().get(274, 1)
            reusable = (
                source.format in ("JPEG", "WEBP")
                and max(source.size) <= REFERENCE_MAX_EDGE
                and orientation == 1
                and not getattr(source, "is_animated", False)
                and source.mode in ("RGB", "RGBA", "L")
            )
            transparent = "A" in source.getbands() or "transparency" in source.info
            profile = source.info.get("icc_profile") if source.mode in ("RGB", "RGBA") else None
            color = {"icc_profile": profile} if profile else {}
            with ImageOps.exif_transpose(source) as upright, upright.convert("RGBA" if transparent else "RGB") as image:
                image.thumbnail((REFERENCE_MAX_EDGE, REFERENCE_MAX_EDGE), Image.Resampling.LANCZOS)
                with io.BytesIO() as output:
                    if transparent:
                        image.save(output, "WEBP", quality=100, alpha_quality=100, **color)
                        encoded = output.getvalue()
                    else:
                        image.save(output, "JPEG", quality=100, subsampling=0, optimize=True, **color)
                        encoded = output.getvalue()
                        # At quality 100, a detailed 4K JPEG can still be very large.
                        if len(encoded) > 8 * 1024 * 1024:
                            output.seek(0)
                            output.truncate()
                            image.save(output, "WEBP", quality=100, **color)
                            if output.tell() < len(encoded):
                                encoded = output.getvalue()
            if reusable and path.stat().st_size <= len(encoded):
                return path.read_bytes()
            return encoded
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise AssetError("无法处理参考图，请重新添加图片") from exc


VIDEO_MIME = {".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime", ".mkv": "video/x-matroska"}
AUDIO_MIME = {".wav": "audio/wav", ".flac": "audio/flac", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".m4a": "audio/mp4"}
FLOW_FILE_MIME = {".svg": "image/svg+xml", ".json": "application/json"}


def save_video_bytes(settings: Settings, store: Store, data: bytes, ext: str = ".mp4") -> dict:
    """Store a generated video like an image asset (content-addressed; width/height are not known, so 0)."""
    return _save_file(settings, store, data, VIDEO_MIME.get(ext.lower(), "video/mp4"))


def save_audio_bytes(settings: Settings, store: Store, data: bytes, ext: str = ".wav") -> dict:
    """Store a generated or edited audio file in the content-addressed asset store."""
    return _save_file(settings, store, data, AUDIO_MIME.get(ext.lower(), "audio/wav"))


def save_flow_file(settings: Settings, store: Store, data: bytes, ext: str) -> dict:
    return _save_file(settings, store, data, FLOW_FILE_MIME[ext])


def _save_file(settings: Settings, store: Store, data: bytes, mime: str) -> dict:
    if not data:
        raise AssetError("空文件")
    asset_id = hashlib.sha1(data).hexdigest()
    path = asset_path(settings, asset_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)
    store.put_asset(asset_id, mime, 0, 0, len(data))
    return {"id": asset_id, "w": 0, "h": 0, "mime": mime}


def thumbnail_path(settings: Settings, asset_id: str, width: int) -> Path:
    """Return a cached WEBP thumbnail no wider than `width`, creating it on first use."""
    width = max(64, min(int(width), 2048))
    src = asset_path(settings, asset_id)
    if not src.exists():
        raise FileNotFoundError(asset_id)
    dst = settings.assets_dir / "thumbs" / f"{asset_id}_{width}.webp"
    if dst.exists():
        return dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as img:
        img = ImageOps.exif_transpose(img)
        if img.width <= width:
            return src
        img.thumbnail((width, width * 4))
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
        tmp = dst.with_suffix(".part")
        img.save(tmp, format="WEBP", quality=85)
        tmp.replace(dst)
    return dst
