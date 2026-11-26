"""PDF / image files -> page images.

Scanned PDFs hold one image per page: take that embedded image at its native resolution
(re-rendering cannot add detail). Digital or mixed pages are rendered at 300 dpi.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

import cv2
import numpy as np
import pymupdf

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
PDF_EXT = {".pdf"}
RENDER_DPI = 300


@dataclass
class Page:
    source: str          # file path
    page_no: int         # 1-based page within the source file
    index: int           # 1-based page across the whole batch
    image: np.ndarray    # BGR
    method: str          # embedded | rendered | image
    dpi: float | None    # effective resolution, when it can be known

    @property
    def width(self) -> int:
        return int(self.image.shape[1])

    @property
    def height(self) -> int:
        return int(self.image.shape[0])


class IngestError(ValueError):
    pass


def _natural_key(p: Path):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", p.name)]


def expand_inputs(paths: Iterable[str | Path]) -> list[Path]:
    """Files as given; folders expanded to their PDFs/images in natural order (2 before 10)."""
    out: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            out += sorted((f for f in p.iterdir() if f.suffix.lower() in IMAGE_EXT | PDF_EXT and f.is_file()),
                          key=_natural_key)
        elif p.is_file():
            if p.suffix.lower() not in IMAGE_EXT | PDF_EXT:
                raise IngestError(f"{p.name}: not a PDF or image file")
            out.append(p)
        else:
            raise IngestError(f"{p}: file or folder not found")
    if not out:
        raise IngestError("no PDF or image files found")
    return out


def _pixmap_to_bgr(pix: pymupdf.Pixmap) -> np.ndarray:
    if pix.alpha:
        pix = pymupdf.Pixmap(pix, 0)  # drop alpha
    if pix.n not in (1, 3):
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)  # CMYK etc. -> RGB
    arr = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)
    return cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR) if pix.n == 1 else cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)


def _rotate(img: np.ndarray, degrees: int) -> np.ndarray:
    d = degrees % 360
    if d == 90:
        return cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    if d == 180:
        return cv2.rotate(img, cv2.ROTATE_180)
    if d == 270:
        return cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return img


def _is_scan_page(page: pymupdf.Page) -> tuple[bool, int | None]:
    """One image covering most of the page and (almost) no text -> a scan."""
    imgs = page.get_images(full=True)
    if len(imgs) != 1:
        return False, None
    xref = imgs[0][0]
    rects = page.get_image_rects(xref)
    if not rects:
        return False, None
    area = sum(abs(r) for r in rects)
    if area < 0.6 * abs(page.rect) or len(page.get_text("text").strip()) > 40:
        return False, None
    return True, xref


def pdf_pages(path: Path, start_index: int) -> Iterator[Page]:
    try:
        doc = pymupdf.open(path)
    except Exception as e:  # noqa: BLE001 - corrupt / encrypted PDFs
        raise IngestError(f"{path.name}: cannot open PDF ({e})") from e
    if doc.needs_pass:
        raise IngestError(f"{path.name}: the PDF is password-protected")
    with doc:
        for i, page in enumerate(doc):
            scan, xref = _is_scan_page(page)
            if scan:
                img = _rotate(_pixmap_to_bgr(pymupdf.Pixmap(doc, xref)), page.rotation)
                inches = max(page.rect.width, page.rect.height) / 72
                dpi = round(max(img.shape[:2]) / inches, 1) if inches else None
                yield Page(str(path), i + 1, start_index + i, img, "embedded", dpi)
            else:
                pix = page.get_pixmap(dpi=RENDER_DPI)  # get_pixmap already applies page rotation
                yield Page(str(path), i + 1, start_index + i, _pixmap_to_bgr(pix), "rendered", RENDER_DPI)


def image_page(path: Path, index: int) -> Page:
    data = np.fromfile(str(path), dtype=np.uint8)  # np.fromfile: works with non-ASCII Windows paths
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise IngestError(f"{path.name}: cannot read image")
    return Page(str(path), 1, index, img, "image", None)


def load_pages(paths: Iterable[str | Path]) -> Iterator[Page]:
    index = 1
    for f in expand_inputs(paths):
        if f.suffix.lower() in PDF_EXT:
            for p in pdf_pages(f, index):
                index += 1
                yield p
        else:
            yield image_page(f, index)
            index += 1


def save_png(img: np.ndarray, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(".png", img)
    if not ok:  # pragma: no cover
        raise IngestError(f"cannot encode {path.name}")
    buf.tofile(str(path))
    return path
