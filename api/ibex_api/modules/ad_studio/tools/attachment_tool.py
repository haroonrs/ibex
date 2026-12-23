"""Reference images for Ad Studio's Generic playground. The browser sends
each attached file base64-encoded; images are used as they are and ZIP
files are unpacked, keeping only the images inside. Every image is
converted to PNG (transparency kept, e.g. for logos) and scaled down to at
most MAX_SIDE pixels so the request to the image model stays small.

Limits keep a single request bounded: MAX_IMAGES images in total (the
OpenAI edits endpoint's own cap is 16), MAX_FILE_BYTES per attached file,
MAX_TOTAL_BYTES for everything attached, and MAX_UNZIPPED_BYTES for what a
ZIP may expand to."""
import base64
import binascii
import os
import re
import zipfile
from io import BytesIO

from PIL import Image, UnidentifiedImageError

MAX_IMAGES = 16
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 40 * 1024 * 1024
MAX_UNZIPPED_BYTES = 80 * 1024 * 1024
MAX_SIDE = 2048
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


class AttachmentError(ValueError):
    """An attachment the playground can't use; the message is shown to the user."""


def _clean_name(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip() or "image"
    return re.sub(r"[^\w.\- ]+", "_", base)[:100]


def _to_png(name: str, data: bytes) -> bytes:
    try:
        img = Image.open(BytesIO(data))
        img.load()
    except (UnidentifiedImageError, OSError) as e:
        raise AttachmentError(f"{name} is not an image the model can use (PNG, JPG, WEBP, GIF or BMP).") from e
    img = img.convert("RGBA") if img.mode in ("RGBA", "LA", "P", "PA") else img.convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    out = BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def _unzip(name: str, data: bytes) -> list:
    try:
        archive = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile as e:
        raise AttachmentError(f"{name} is not a valid ZIP file.") from e
    members = [m for m in archive.infolist()
               if not m.is_dir()
               and not m.filename.startswith("__MACOSX/")
               and not os.path.basename(m.filename).startswith(".")
               and os.path.splitext(m.filename)[1].lower() in IMAGE_EXTENSIONS]
    if sum(m.file_size for m in members) > MAX_UNZIPPED_BYTES:
        raise AttachmentError(f"{name} unpacks to more than {MAX_UNZIPPED_BYTES // (1024 * 1024)} MB of images.")
    if not members:
        raise AttachmentError(f"{name} has no images in it (PNG, JPG, WEBP, GIF or BMP).")
    return [(m.filename, archive.read(m)) for m in members]


def prepare_attachments(items: list) -> list:
    """items: [{"name": str, "data": base64 str}]. Returns [(name, png_bytes)]
    in attachment order (a ZIP's images in archive order), names unique.
    Raises AttachmentError with a user-facing message."""
    files, total = [], 0
    for item in items or []:
        name = _clean_name(item.get("name", ""))
        raw = item.get("data") or ""
        if "," in raw[:100] and raw.startswith("data:"):
            raw = raw.split(",", 1)[1]
        try:
            data = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError) as e:
            raise AttachmentError(f"{name} could not be read. Attach it again.") from e
        if len(data) > MAX_FILE_BYTES:
            raise AttachmentError(f"{name} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise AttachmentError(f"Attachments are larger than {MAX_TOTAL_BYTES // (1024 * 1024)} MB in total.")
        if name.lower().endswith(".zip") or data[:4] == b"PK\x03\x04":
            files.extend(_unzip(name, data))
        else:
            files.append((name, data))
        if len(files) > MAX_IMAGES:
            raise AttachmentError(f"At most {MAX_IMAGES} images can be used at once (ZIP contents count too).")

    result, seen = [], set()
    for name, data in files:
        clean = _clean_name(name)
        stem, ext = os.path.splitext(clean)
        unique, n = clean, 2
        while unique.lower() in seen:
            unique, n = f"{stem}-{n}{ext}", n + 1
        seen.add(unique.lower())
        result.append((unique, _to_png(unique, data)))
    return result
