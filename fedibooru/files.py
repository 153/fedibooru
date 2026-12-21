"""Pictures on disk. Each is kept once, under its SHA-256, however many posts show it.

Location and camera details are taken out without touching the picture itself, so nothing gets blurrier. Only a JPEG
that has to be turned the right way up is saved again.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import tempfile
import warnings
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from .config import settings
from .errors import ServiceError

TYPES = {"JPEG": ("image/jpeg", "jpg"), "PNG": ("image/png", "png"), "GIF": ("image/gif", "gif"), "WEBP": ("image/webp", "webp")}
SOUND_AND_VIDEO = {"MP3": ("audio/mpeg", "mp3"), "MP4": ("video/mp4", "mp4"), "WEBM": ("video/webm", "webm")}
ALL_TYPES = {**TYPES, **SOUND_AND_VIDEO}
MEDIA_TYPES = {ext: media for media, ext in ALL_TYPES.values()}
CAN_READ = "It takes JPEG, PNG, GIF, WebP, MP3, MP4 and WebM."
# MP4s with these brands are ordinary video. Others that start the same way, such as HEIC photos, aren't.
MP4_BRANDS = {b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ", b"M4A ", b"dash", b"mmp4", b"MSNV"}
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
        raise ServiceError(f"That isn't a picture this server can read. {CAN_READ}") from None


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
        raise ServiceError(f"That file is too big. The most is {settings.upload_max_mb} MB.", 413)
    if kind := sound_or_video(data):
        return _read_media(data, kind)
    img = _open(data)
    kind = img.format
    if kind == "MPO":                            # a camera's JPEG with more pictures after it (3D, depth): keep the first
        offsets = getattr(img, "_MpoImageFile__mpoffsets", None) or []
        if len(offsets) > 1:
            data = data[:offsets[1]]
        kind = "JPEG"
    if kind not in TYPES:
        raise ServiceError(f"That isn't a picture this server can read. {CAN_READ}")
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


# ---- sound and video ----------------------------------------------------------------------------------
# Python can tell what these are and take out where a video was filmed. Pictures from inside a video, and making sure it
# plays, need ffmpeg: without it, videos get a plain tile instead of a thumbnail.


def sound_or_video(data: bytes) -> str | None:
    if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0 and data[1] & 0x06):
        return "MP3"
    if data[4:8] == b"ftyp" and data[8:12] in MP4_BRANDS:
        return "MP4"
    if data[:4] == b"\x1a\x45\xdf\xa3" and b"webm" in data[:64]:
        return "WEBM"
    return None


def is_image(media_type: str) -> bool:
    return media_type.startswith("image/")


def _boxes(data: bytearray, start: int, end: int):
    """The boxes of an MP4 between two places: (where it starts, where its insides start, where it ends, its type)."""
    at = start
    while at + 8 <= end:
        size, kind, inside = int.from_bytes(data[at:at + 4], "big"), bytes(data[at + 4:at + 8]), at + 8
        if size == 1 and at + 16 <= end:
            size, inside = int.from_bytes(data[at + 8:at + 16], "big"), at + 16
        elif size == 0:
            size = end - at
        if size < inside - at or at + size > end:
            return
        yield at, inside, at + size, kind
        at += size


def _strip_mp4(data: bytes) -> bytes:
    """Without the details phones add, such as where it was filmed. They're blanked where they are, so that
    nothing moves and the video still plays."""
    out = bytearray(data)
    for _, inside, end, kind in list(_boxes(out, 0, len(out))):
        if kind != b"moov":
            continue
        tracks = [(i, e) for _, i, e, k in _boxes(out, inside, end) if k == b"trak"]
        for box_start, box_inside, box_end, box_kind in [*_boxes(out, inside, end),
                                                         *(b for i, e in tracks for b in _boxes(out, i, e))]:
            if box_kind in (b"udta", b"meta"):
                out[box_start + 4:box_start + 8] = b"free"
                out[box_inside:box_end] = bytes(box_end - box_inside)
    return bytes(out)


def _vint(data: bytes, at: int) -> tuple[int, int]:
    """An EBML number: its value, and how many bytes it takes."""
    first = data[at]
    length = 9 - first.bit_length() if first else 9
    if length > 8 or at + length > len(data):
        raise ValueError
    value = first & (0xFF >> length)
    for b in data[at + 1:at + length]:
        value = value << 8 | b
    return value, length


def _void(length: int) -> bytes:
    """An EBML Void element, filler that players skip, exactly this long (at least 2 bytes)."""
    size_length = min(length - 1, 8)
    return b"\xec" + (1 << 7 * size_length | length - 1 - size_length).to_bytes(size_length, "big") + bytes(length - 1 - size_length)


def _elements(data: bytearray, start: int, end: int):
    """The EBML elements between two places: (where it starts, where its insides start, where it ends, its id)."""
    at = start
    while at + 2 <= end:
        id_length = 9 - data[at].bit_length() if data[at] else 9
        if id_length > 4:
            return
        size, n = _vint(data, at + id_length)
        inside = at + id_length + n
        if inside + size > end:
            return
        yield at, inside, inside + size, bytes(data[at:at + id_length])
        at = inside + size


INFO, TITLE, TAGS, SEGMENT = b"\x15\x49\xa9\x66", b"\x7b\xa9", b"\x12\x54\xc3\x67", b"\x18\x53\x80\x67"


def _strip_webm(data: bytes) -> bytes:
    """Without its title and Tags, which can say anything about where it came from. They become filler of the same size."""
    out = bytearray(data)
    try:
        for _, inside, end, element in list(_elements(out, 0, len(out))):
            if element != SEGMENT:
                continue
            for at, part_inside, part_end, part in list(_elements(out, inside, end)):
                if part == TAGS:
                    out[at:part_end] = _void(part_end - at)
                elif part == INFO:
                    for title_at, _, title_end, kind in list(_elements(out, part_inside, part_end)):
                        if kind == TITLE:
                            out[title_at:title_end] = _void(title_end - title_at)
    except (ValueError, IndexError):
        return data
    return bytes(out)


def ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def _probe(path: str) -> tuple[int, int] | None:
    """The size of the video, (0, 0) for sound, or None if it has neither. Without ffmpeg, (0, 0)."""
    probe = shutil.which("ffprobe")
    if not probe:
        return 0, 0
    try:
        found = subprocess.run([probe, "-v", "error", "-show_entries", "stream=codec_type,width,height", "-of", "json", path],
                               capture_output=True, timeout=30, check=False)
        streams = json.loads(found.stdout or b"{}").get("streams") or []
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    for stream in streams:
        if stream.get("codec_type") == "video" and stream.get("width"):
            return int(stream["width"]), int(stream["height"])
    return (0, 0) if any(s.get("codec_type") == "audio" for s in streams) else None


def _read_media(data: bytes, kind: str) -> Picture:
    data = {"MP4": _strip_mp4, "WEBM": _strip_webm}.get(kind, lambda d: d)(data)
    media_type, ext = SOUND_AND_VIDEO[kind]
    with tempfile.TemporaryDirectory() as folder:
        name = os.path.join(folder, f"upload.{ext}")
        with open(name, "wb") as f:
            f.write(data)
        size = _probe(name)
    if size is None:
        raise ServiceError(f"That {ext.upper()} file can't be played.")
    width, height = (0, 0) if kind == "MP3" else size
    return Picture(data, hashlib.sha256(data).hexdigest(), ext, media_type, width, height)


def _frame(path: Path) -> bytes | None:
    """A picture from early in a video, or None."""
    tool = ffmpeg()
    if not tool:
        return None
    for at in ("1", "0"):
        try:
            done = subprocess.run([tool, "-v", "error", "-nostdin", "-ss", at, "-i", str(path), "-frames:v", "1",
                                   "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True, timeout=60, check=False)
        except (subprocess.SubprocessError, OSError):
            return None
        if done.returncode == 0 and done.stdout:
            return done.stdout
    return None


def _tile(kind: str) -> bytes:
    """A thumbnail for sound, or for a video with no picture from it: a music note and MP3, or a play sign."""
    from PIL import ImageDraw, ImageFont
    img = Image.new("RGB", (THUMB, THUMB), (52, 60, 70))
    draw, ink = ImageDraw.Draw(img), (235, 238, 242)
    if kind == "mp3":
        draw.ellipse((88, 150, 136, 186), fill=ink)                 # two notes joined by a beam
        draw.ellipse((172, 136, 220, 172), fill=ink)
        draw.rectangle((126, 70, 136, 170), fill=ink)
        draw.rectangle((210, 56, 220, 156), fill=ink)
        draw.polygon([(126, 70), (220, 56), (220, 80), (126, 94)], fill=ink)
        label = "MP3"
    else:
        draw.ellipse((100, 60, 200, 160), outline=ink, width=8)
        draw.polygon([(135, 85), (135, 135), (178, 110)], fill=ink)
        label = "VIDEO"
    try:
        font = ImageFont.load_default(size=54)
    except TypeError:                                                # an old Pillow, without sizes
        font = ImageFont.load_default()
    box = draw.textbbox((0, 0), label, font=font)
    draw.text(((THUMB - (box[2] - box[0])) / 2 - box[0], 205), label, fill=ink, font=font)
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=90)
    return buf.getvalue()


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
    if thumb_path(picture.sha256).exists():
        return
    if is_image(picture.media_type):
        thumb = _small(_open(picture.data), THUMB)
    elif picture.ext == "mp3":
        thumb = _tile("mp3")
    else:
        frame = _frame(path(picture.sha256, picture.ext))
        try:
            thumb = _small(_open(frame), THUMB) if frame else _tile("video")
        except ServiceError:
            thumb = _tile("video")
    _write(thumb_path(picture.sha256), thumb)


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


def save_banner(data: bytes) -> str:
    """The wide picture at the top of someone's page. Kept beside the logos."""
    if len(data) > 5_000_000:
        raise ServiceError("A banner can have up to 5 MB.", 413)
    small = _small(_open(data), 1500)
    name = hashlib.sha256(small).hexdigest()[:32]
    _write(logo_path(name), small)
    return name


DIGIT_MOST, DIGIT_PIXELS = 500_000, 400


def save_digit(data: bytes) -> str:
    """One picture of a post counter's set. Its name is made from what's in it, so it can be kept in browsers for good."""
    if len(data) > DIGIT_MOST:
        raise ServiceError(f"Each digit can have up to {DIGIT_MOST // 1000} kB.", 413)
    picture = read(data, DIGIT_MOST)
    if not is_image(picture.media_type):
        raise ServiceError("Each digit must be a picture: PNG, GIF, WebP or JPEG.")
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
