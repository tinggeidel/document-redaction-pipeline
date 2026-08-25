"""OCR helpers shared by the classification, anchor, and pricing stages.

The OCR stack is imported lazily. Bundle splitting and matching work on the
PDF text layer alone, so someone can run and test that half of the pipeline on
a machine with no Tesseract installed. Importing pytesseract at module scope
would take that away for no benefit.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

from . import config


def ocr_imports():
    """Import the OCR stack, with an error message that says what to install."""
    try:
        import pypdfium2
        import pytesseract
        from PIL import Image  # noqa: F401
    except ImportError as e:
        raise RuntimeError(
            "This stage needs the OCR extras. Install with: "
            "pip install pypdfium2 pytesseract pillow  "
            "(and the Tesseract binary itself)"
        ) from e
    return pypdfium2, pytesseract


def render_page(pdf_path: Path, page_index: int, dpi: int = config.OCR_RENDER_DPI):
    """Render one PDF page to a PIL image."""
    pypdfium2, _ = ocr_imports()
    doc = pypdfium2.PdfDocument(str(pdf_path))
    try:
        return doc[page_index].render(scale=dpi / 72.0).to_pil()
    finally:
        doc.close()


def render_fitz_page(page, dpi: int = config.ANCHOR_RENDER_DPI):
    """Render an already-open PyMuPDF page to a PIL image."""
    from PIL import Image

    pix = page.get_pixmap(dpi=dpi)
    return Image.open(io.BytesIO(pix.tobytes("png")))


def word_boxes(image, psm: str = "6") -> list[dict]:
    """OCR an image and return one dict per confident word.

    Page segmentation mode is a real parameter, not a default worth accepting.
    Mode 6 treats the page as a single uniform block. Mode 3, Tesseract's
    default, gives up on the narrow right-hand rate column entirely: the rate
    values never enter the token stream, so the pricing detector cannot target
    them and the verifier cannot notice they were missed. Mode 11 (sparse
    text) is used for anchor detection, where the goal is isolated header words
    rather than a block.
    """
    _, pytesseract = ocr_imports()
    data = pytesseract.image_to_data(
        image, output_type=pytesseract.Output.DICT, config=f"--psm {psm}"
    )

    words: list[dict] = []
    for i in range(len(data["text"])):
        text = (data["text"][i] or "").strip()
        if not text:
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            continue
        if conf < 0:  # Tesseract uses -1 for structural, non-word rows
            continue
        x, y = int(data["left"][i]), int(data["top"][i])
        w, h = int(data["width"][i]), int(data["height"][i])
        words.append(
            {"txt": text, "conf": conf, "x0": x, "y0": y, "x1": x + w, "y1": y + h,
             "w": w, "h": h}
        )
    return words


def header_text(image) -> tuple[str, float]:
    """OCR the top band of a page. Returns (normalized text, mean confidence).

    Only the header is needed to classify a page and to read its "Page X of Y"
    marker, and cropping keeps a full-page OCR out of the hot loop.
    """
    w, h = image.size
    crop = image.crop((0, 0, w, int(h * config.OCR_HEADER_TOP_FRACTION)))
    words = word_boxes(crop, psm="3")

    if not words:
        return "", 0.0

    text = re.sub(r"\s+", " ", " ".join(word["txt"] for word in words)).strip()
    mean_conf = sum(word["conf"] for word in words) / len(words)
    return text, mean_conf


def page_of_to_int(raw: str) -> int | None:
    """Coerce the X in "Page X of Y", tolerating OCR letter-for-digit slips.

    On scanned forms Tesseract routinely reads the 1 in "Page 1 of 2" as l, I,
    i, L, or a pipe. Every one of those has been seen in production output.
    """
    mapped = (
        raw.replace("l", "1")
        .replace("L", "1")
        .replace("I", "1")
        .replace("i", "1")
        .replace("|", "1")
    )
    try:
        return int(mapped)
    except ValueError:
        return None


def tesseract_available() -> bool:
    """True if the OCR stack and the Tesseract binary are both usable."""
    try:
        _, pytesseract = ocr_imports()
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False
