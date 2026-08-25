"""Classifying each page of a bundle, and deciding whether it can be delivered.

Two things happen here. `classify_bundle` labels every page by document type.
`review_reason` looks at the labelled bundle and returns the reason it must go
to a human, or None if it may go to the customer.

Keeping the second one a pure function of the first is deliberate. Whether a
packet is safe to deliver is the single most consequential decision the
pipeline makes, and it is worth being able to test that decision against a
hand-built bundle without rendering a PDF.
"""

from __future__ import annotations

import logging
import re

from pypdf import PdfReader

from . import config, ocr
from .config import CarrierProfile
from .models import Bundle, BundleClassification, PageClassification

log = logging.getLogger(__name__)


def classify_text(text: str, profile: CarrierProfile) -> str:
    """Apply the profile's document-type rules. First match wins."""
    for doc_type, patterns in profile.doc_type_rules:
        for pattern in patterns:
            if re.search(pattern, text, flags=re.IGNORECASE):
                return doc_type
    return "Unknown"


def classify_bundle(
    reader: PdfReader,
    pdf_path: str,
    bundle: Bundle,
    profile: CarrierProfile,
    *,
    invoice_page_set: set[int],
    detect_pricing=None,
) -> BundleClassification:
    """Label every page in a bundle.

    Invoice pages were already identified from the text layer during the split
    and are labelled without OCR. Everything else is rendered and read.

    `detect_pricing` is injected rather than imported so this module stays
    testable without the redaction stack, and so the pricing pass can reuse the
    page image this function already rendered instead of rasterizing it twice.
    """
    classifications: list[PageClassification] = []

    for page_index in range(bundle.start_page, bundle.end_page):
        if page_index in invoice_page_set:
            text = reader.pages[page_index].extract_text() or ""
            pm = profile.page_of_re.search(text)
            classifications.append(
                PageClassification(
                    page_index=page_index,
                    doc_type="Invoice",
                    header_text=text.split("\n", 1)[0].strip()[:200],
                    ocr_confidence=None,
                    page_of=(int(pm.group(1)), int(pm.group(2))) if pm else None,
                )
            )
            continue

        try:
            image = ocr.render_page(pdf_path, page_index)
            header, conf = ocr.header_text(image)
        except Exception as e:
            # A page we cannot read is a page we cannot vouch for. Label it
            # Unknown so the bundle routes to review, and keep going.
            log.warning("OCR failed on page %d: %s", page_index + 1, e)
            classifications.append(
                PageClassification(
                    page_index=page_index,
                    doc_type="Unknown",
                    header_text=f"(OCR error: {e})",
                    ocr_confidence=0.0,
                    page_of=None,
                )
            )
            continue

        doc_type = classify_text(header, profile)

        page_of = None
        pm = config.PAGE_OF_OCR_RE.search(header)
        if pm:
            x = ocr.page_of_to_int(pm.group(1))
            if x is not None:
                page_of = (x, int(pm.group(2)))

        # Only plan redactions for priced pages we are confident about.
        # A low-confidence page is already headed for review, so paying for a
        # second OCR pass on it buys nothing.
        pricing = None
        if (
            detect_pricing is not None
            and doc_type in profile.priced_page_types
            and conf >= config.OCR_CONFIDENCE_THRESHOLD
        ):
            try:
                pricing = detect_pricing(pdf_path, page_index, profile, image=image)
            except Exception as e:
                log.warning("Pricing detection failed on page %d: %s", page_index + 1, e)

        classifications.append(
            PageClassification(
                page_index=page_index,
                doc_type=doc_type,
                header_text=header[:200],
                ocr_confidence=conf,
                page_of=page_of,
                pricing=pricing,
            )
        )

    return BundleClassification(bundle=bundle, pages=classifications)


def review_reason(bc: BundleClassification, profile: CarrierProfile) -> str | None:
    """Why this bundle must go to a human, or None if it may be delivered.

    Checked in priority order, most diagnostic first. The order only affects
    which reason gets reported, not whether the packet is held.

    The governing rule for every branch below: when the pipeline is unsure, it
    routes away from the customer. There is no branch that resolves doubt in
    favour of delivering.
    """
    types = bc.doc_types

    # An invoice with no shipping document behind it is not a failure, it is a
    # packet the carrier has not finished assembling. Emails do not count as
    # supporting documents; they are correspondence about the shipment.
    substantive = [t for t in types if t not in ("Invoice", "Email")]
    if not substantive:
        return "Awaiting supporting documents"

    if any(t == "Unknown" for t in types):
        return "Unknown document type"

    if bc.low_confidence_pages:
        return "Low OCR confidence"

    # Both a bill of lading and a delivery receipt are expected. Either one
    # missing means the packet is incomplete or a page was mislabelled, and
    # both possibilities want the same treatment.
    if not ("BOL" in types and "POD" in types):
        return "Missing expected document"

    # Residual pricing found by the post-redaction verifier. The distinction
    # matters to whoever picks the packet up: pricing left on a rate page is a
    # redaction that did not fully land, while pricing on any other page means
    # a value turned up somewhere the layout said it would not.
    for page in bc.pages:
        if page.pricing is None:
            continue
        if page.pricing.verification_clean is False:
            if page.doc_type in profile.priced_page_types:
                return "Pricing detected, redaction unclear"
            return "Currency pattern in unexpected location"

    return None
