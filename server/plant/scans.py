"""Read uploaded scans, and turn their pages into images."""

from io import BytesIO
from pathlib import PurePath

import pypdfium2
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from PIL import Image, ImageOps, UnidentifiedImageError

from .models import Scan

IMAGES = {"JPEG", "PNG", "WEBP"}
MAX_PAGES = 200
LONGEST_SIDE = 2400
# Parts of a page as (top, bottom), overlapping so that no line is cut in two.
PARTS = {"whole": (0, 1), "top": (0, 0.4), "middle": (0.3, 0.7), "bottom": (0.6, 1)}


def count_pages(file):
    """Check an upload and return its number of pages."""
    data = file.read()
    file.seek(0)
    if data.startswith(b"%PDF"):
        try:
            with pypdfium2.PdfDocument(data) as pdf:
                pages = len(pdf)
        except pypdfium2.PdfiumError:
            raise ValidationError("This PDF can't be opened. It may be damaged or need a password.")
        if not 0 < pages <= MAX_PAGES:
            raise ValidationError(f"A PDF can have up to {MAX_PAGES} pages. This one has {pages}.")
        return pages
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format in IMAGES:
                image.verify()
                return 1
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        pass
    raise ValidationError("Upload a PDF, or a JPEG, PNG or WebP photo.")


def add(file, user):
    """Keep an uploaded file as a scan, if it is one."""
    return Scan.objects.create(
        name=PurePath(file.name).stem[:200], page_count=count_pages(file), file=file, uploaded_by=user
    )


def page_image(scan, page):
    """One page as JPEG. It is drawn once, then kept beside the scan."""
    path = f"{scan.file.name}.pages/{page}.jpg"
    if not default_storage.exists(path):
        with scan.file.open("rb") as f:
            data = f.read()
        if data.startswith(b"%PDF"):
            with pypdfium2.PdfDocument(data) as pdf:
                sheet = pdf[page - 1]
                image = sheet.render(scale=LONGEST_SIDE / max(sheet.get_size())).to_pil()
        else:
            image = ImageOps.exif_transpose(Image.open(BytesIO(data)))
            image.thumbnail((LONGEST_SIDE, LONGEST_SIDE))
        default_storage.save(path, ContentFile(jpeg(image)))
    with default_storage.open(path) as f:
        return f.read()


def page_part(scan, page, part="whole", longest=1568):
    """A page, or part of one, small enough to send to Claude."""
    top, bottom = PARTS[part]
    image = Image.open(BytesIO(page_image(scan, page)))
    image = image.crop((0, int(image.height * top), image.width, int(image.height * bottom)))
    image.thumbnail((longest, longest))
    return jpeg(image)


def jpeg(image):
    out = BytesIO()
    image.convert("RGB").save(out, "JPEG", quality=82)
    return out.getvalue()


def delete(scan):
    folder = f"{scan.file.name}.pages"
    if default_storage.exists(folder):
        for name in default_storage.listdir(folder)[1]:
            default_storage.delete(f"{folder}/{name}")
        default_storage.delete(folder)
    scan.file.delete(save=False)
    scan.delete()
