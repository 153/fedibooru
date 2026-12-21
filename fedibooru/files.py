"""Pictures on disk. Each is kept once, under its SHA-256, however many posts show it.

Location and camera details are taken out without touching the picture itself, so nothing gets blurrier. Only a JPEG
that has to be turned the right way up is saved again.
"""

from __future__ import annotations

import hashlib
import io
import os
import struct
import tempfile
import warnings
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from .config import settings
from .errors import ServiceError

TYPES = {"JPEG": ("image/jpeg", "jpg"), "PNG": ("image/png", "png"), "GIF": ("image/gif", "gif"), "WEBP": ("image/webp", "webp")}
MEDIA_TYPES = {ext: media for media, ext in TYPES.values()}
MAX_PIXELS = 100_000_000       # refuse pictures that unpack to more than memory can hold
THUMB = 300
LOGO = 256


@dataclass
class Picture:
    data: bytes
    sha256: str
    ext: str
    media_type: str
    width: int
    height: int


def _open(data: bytes) -> Image.Image:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data), formats=list(TYPES))
            if img.width * img.height > MAX_PIXELS:
                raise ServiceError("That picture has too many pixels.")
            img.load()
            return img
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError, struct.error, Image.DecompressionBombError):
        raise ServiceError("That isn't a picture this server can read. It takes JPEG, PNG, GIF and WebP.") from None


def _strip_jpeg(data: bytes) -> bytes:
    """Without Exif, XMP, Photoshop details and comments. The colour profile stays."""
    out, at = bytearray(data[:2]), 2
    while at + 4 <= len(data) and data[at] == 0xFF:
        marker = data[at + 1]
        if marker == 0xFF:                       # padding
            at += 1
            continue
        if marker == 0xDA:                       # the picture itself starts here
            break
        size = 2 + int.from_bytes(data[at + 2:at + 4], "big")
        if marker not in (0xE1, 0xED, 0xFE) and not (marker == 0xE2 and data[at + 4:at + 8] == b"MPF\0"):
            out += data[at:at + size]
        at += size
    return bytes(out + data[at:])


def _strip_png(data: bytes) -> bytes:
    out, at = bytearray(data[:8]), 8
    while at + 12 <= len(data):
        size, kind = int.from_bytes(data[at:at + 4], "big"), data[at + 4:at + 8]
        if kind not in (b"eXIf", b"tEXt", b"zTXt", b"iTXt", b"tIME"):
            out += data[at:at + 12 + size]
        at += 12 + size
        if kind == b"IEND":
            break
    return bytes(out)


def _strip_webp(data: bytes) -> bytes:
    out, at = bytearray(), 12
    while at + 8 <= len(data):
        kind, size = data[at:at + 4], int.from_bytes(data[at + 4:at + 8], "little")
        end = at + 8 + size + size % 2
        chunk = bytearray(data[at:end])
        if kind == b"VP8X" and size >= 1:
            chunk[8] &= ~0x0C                    # it says whether there's Exif and XMP
        if kind not in (b"EXIF", b"XMP "):
            out += chunk
        at = end
    return b"RIFF" + (len(out) + 4).to_bytes(4, "little") + b"WEBP" + bytes(out)


def read(data: bytes, most: int | None = None) -> Picture:
    """Check a picture and take out what it says about where and how it was made. `most`: bytes, if not the usual limit."""
    if not data:
        raise ServiceError("Choose a picture first.")
    if len(data) > (most or settings.upload_max_bytes):
        raise ServiceError(f"That picture is too big. The most is {settings.upload_max_mb} MB.", 413)
    img = _open(data)
    kind = img.format
    if kind == "MPO":                            # a camera's JPEG with more pictures after it (3D, depth): keep the first
        offsets = getattr(img, "_MpoImageFile__mpoffsets", None) or []
        if len(offsets) > 1:
            data = data[:offsets[1]]
        kind = "JPEG"
    if kind not in TYPES:
        raise ServiceError("That isn't a picture this server can read. It takes JPEG, PNG, GIF and WebP.")
    if kind == "JPEG" and img.getexif().get(0x0112, 1) not in (0, 1):
        buf, icc = io.BytesIO(), img.info.get("icc_profile")
        ImageOps.exif_transpose(img).save(buf, "JPEG", quality=95, subsampling=0,
                                          **({"icc_profile": icc} if icc else {}))
        data = buf.getvalue()
    strip = {"JPEG": _strip_jpeg, "PNG": _strip_png, "WEBP": _strip_webp}.get(kind)
    if strip:
        data = strip(data)
        img = _open(data)                        # it must still open
    media_type, ext = TYPES[kind]
    return Picture(data, hashlib.sha256(data).hexdigest(), ext, media_type, img.width, img.height)


# ---- where they are ---------------------------------------------------------------------------------


def _folder(name: str, key: str) -> Path:
    return Path(settings.files) / name / key[:2]


def path(sha256: str, ext: str) -> Path:
    return _folder("pictures", sha256) / f"{sha256}.{ext}"


def thumb_path(key: str) -> Path:
    """`key`: a picture's SHA-256."""
    return _folder("thumbs", key) / f"{key}.webp"


def _write(target: Path, data: bytes) -> None:
    """All at once, so that nobody ever sees half a file."""
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _small(img: Image.Image, most: int) -> bytes:
    img.seek(0)
    img = img.convert("RGBA" if img.has_transparency_data else "RGB")
    img.thumbnail((most, most), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=82)
    return buf.getvalue()


def save(picture: Picture) -> None:
    _write(path(picture.sha256, picture.ext), picture.data)
    _write(thumb_path(picture.sha256), _small(_open(picture.data), THUMB))


def save_thumb(key: str, data: bytes) -> None:
    """A thumbnail from another server. It's drawn again, so it's certain to be a small picture and nothing else."""
    _write(thumb_path(key), _small(_open(data), THUMB))


def save_logo(data: bytes) -> str:
    if len(data) > 2_000_000:
        raise ServiceError("A logo can have up to 2 MB.", 413)
    small = _small(_open(data), LOGO)
    name = hashlib.sha256(small).hexdigest()[:32]
    _write(logo_path(name), small)
    return name


DIGIT_MOST, DIGIT_PIXELS = 500_000, 400


def save_digit(data: bytes) -> str:
    """One picture of a post counter's set. Its name is made from what's in it, so it can be kept in browsers for good."""
    if len(data) > DIGIT_MOST:
        raise ServiceError(f"Each digit can have up to {DIGIT_MOST // 1000} kB.", 413)
    picture = read(data, DIGIT_MOST)
    if max(picture.width, picture.height) > DIGIT_PIXELS:
        raise ServiceError(f"Each digit can be up to {DIGIT_PIXELS} pixels wide and high.")
    name = f"{picture.sha256[:32]}.{picture.ext}"
    _write(digit_path(name), picture.data)
    return name


def digit_path(name: str) -> Path:
    return Path(settings.files) / "counters" / name


def logo_path(name: str) -> Path:
    return _folder("logos", name) / f"{name}.webp"


def delete(sha256: str, ext: str) -> None:
    path(sha256, ext).unlink(missing_ok=True)
    thumb_path(sha256).unlink(missing_ok=True)
