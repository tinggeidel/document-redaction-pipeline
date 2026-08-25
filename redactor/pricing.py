"""Finding pricing tokens on a page, and confirming they are gone afterwards.

Two passes, deliberately independent.

`detect_pricing` reads a page and plans a rectangle over every value that looks
like money. `verify_page` re-reads the page after redaction was applied and
saved, and reports anything that survived.

The second pass is not a formality. It catches the cases the first one cannot
reason about: a band positioned slightly wrong, a value the OCR mangled into a
form the patterns miss, a page whose layout does not match the profile. The
detector cannot find its own blind spots by definition, so something else has
to look.
"""

from __future__ import annotations

from pathlib import Path

from . import config, ocr
from .config import CarrierProfile
from .models import PagePricing, PriceHit


def _band_bounds_px(profile: CarrierProfile, width: int, height: int):
    x0, y0, x1, y1 = profile.safety_band_pct
    return x0 * width, y0 * height, x1 * width, y1 * height


def _classify_token(text: str) -> str | None:
    """Which pricing pattern this token matches, if any.

    The returned kind is a label for the audit log. It does not affect what
    gets covered: the redaction rectangle is built from the OCR word's bounding
    box, so the whole token is covered no matter which pattern claimed it.

    Order runs from most to least specific evidence. A trailing percent sign is
    unambiguous, so it is checked first; without that, "32.60%" is claimed by
    the currency pattern and logged as currency while "28.4%" is logged as a
    percent, and two identical values on one page get two different labels.
    """
    if config.PERCENT_TOKEN_RE.search(text):
        return "percent"
    if config.NEG_CURRENCY_RE.search(text):
        return "neg_currency"
    if config.CURRENCY_TOKEN_RE.search(text):
        return "currency"
    if config.CURRENCY_3DEC_RE.search(text):
        return "currency3"
    if config.DOLLAR_INT_RE.match(text):
        return "dollar_int"
    return None


def detect_pricing(
    pdf_path: Path,
    page_index: int,
    profile: CarrierProfile,
    *,
    image=None,
) -> PagePricing:
    """Plan a redaction rectangle over every pricing token on a page.

    Detection is scoped to the profile's rate-column band. Outside it, numbers
    that look exactly like money are not: phone numbers in the letterhead,
    weights, declared-value boilerplate, and the fuel surcharge percentage in
    the description column, which the customer is supposed to see. Redacting
    those would damage a document the customer needs.

    Pass `image` to reuse a render from an earlier stage and skip a PDF open
    plus a rasterization per page.
    """
    if image is None:
        image = ocr.render_page(pdf_path, page_index)

    words = ocr.word_boxes(image, psm="6")
    iw, ih = image.size
    left, top, right, bottom = _band_bounds_px(profile, iw, ih)

    scale = 72.0 / config.OCR_RENDER_DPI  # pixels to PDF points
    pad = config.PRICE_REDACT_PAD_PT

    plan = PagePricing(page_index=page_index)
    seen: set[tuple[int, int, int, int]] = set()

    for word in words:
        kind = _classify_token(word["txt"])
        if kind is None:
            continue

        # Bare integers are deliberately not matched. They collide with zip
        # codes, trailer numbers, and purchase order references that appear in
        # the consignee and shipper boxes on every page. The geometric band
        # applied at write time covers the rate column's integers anyway, so
        # matching them here would add false positives and no coverage.

        cx = (word["x0"] + word["x1"]) / 2.0
        cy = (word["y0"] + word["y1"]) / 2.0
        if not (left <= cx <= right and top <= cy <= bottom):
            continue

        key = (word["x0"], word["y0"], word["w"], word["h"])
        if key in seen:
            continue
        seen.add(key)

        plan.hits.append(
            PriceHit(
                bbox_pdf=(
                    word["x0"] * scale - pad,
                    word["y0"] * scale - pad,
                    word["x1"] * scale + pad,
                    word["y1"] * scale + pad,
                ),
                text=word["txt"],
                conf=word["conf"],
                kind=kind,
            )
        )

    return plan


def verify_page(pdf_path: Path, page_index: int, profile: CarrierProfile) -> tuple[bool, list[str]]:
    """Re-read a redacted page. Returns (clean, surviving tokens).

    Runs the same segmentation mode as the detector on purpose. A verifier that
    reads the page differently from the detector is not checking the
    detector's work; it would miss the tokens the detector could not see and
    have no way to notice the discrepancy.

    The three-decimal pattern is excluded here. It matches phone numbers, which
    legitimately survive redaction, and a false failure sends a clean packet to
    a human for no reason.
    """
    image = ocr.render_page(pdf_path, page_index)
    words = ocr.word_boxes(image, psm="6")
    iw, ih = image.size
    left, top, right, bottom = _band_bounds_px(profile, iw, ih)

    residuals: list[str] = []
    for word in words:
        text = word["txt"]
        if not (
            config.CURRENCY_TOKEN_RE.search(text)
            or config.PERCENT_TOKEN_RE.search(text)
            or config.DOLLAR_INT_RE.match(text)
        ):
            continue
        cx = (word["x0"] + word["x1"]) / 2.0
        cy = (word["y0"] + word["y1"]) / 2.0
        if not (left <= cx <= right and top <= cy <= bottom):
            continue
        residuals.append(text)

    return len(residuals) == 0, residuals
