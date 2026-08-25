"""Data structures passed between pipeline stages.

These are deliberately plain: every stage takes and returns dataclasses, so a
stage can be exercised in a test without standing up the stage before it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import config


@dataclass
class InvoicePage:
    """A PDF page identified as an invoice page from its text layer."""

    page_index: int  # 0-based, in the combined source PDF
    shipment_id: str
    page_of: tuple[int, int] | None  # (this_page, total) or None


@dataclass
class Bundle:
    """One shipment's contiguous run of pages.

    Starts at an invoice page (or the first page of a multi-page invoice) and
    ends just before the next bundle begins.
    """

    shipment_id: str
    start_page: int  # 0-based, inclusive
    end_page: int  # 0-based, exclusive
    invoice_page_indices: list[int] = field(default_factory=list)

    @property
    def page_count(self) -> int:
        return self.end_page - self.start_page


@dataclass
class MatchResult:
    bundle: Bundle
    matched_id: str | None  # manifest value that matched, if any
    tier: int | None  # which matching tier succeeded: 1, 2, or 3


@dataclass
class PriceHit:
    """One pricing token located on a page, and the box to cover it with."""

    bbox_pdf: tuple[float, float, float, float]  # PDF points, top-left origin
    text: str
    conf: float
    kind: str  # currency | neg_currency | currency3 | percent | dollar_int


@dataclass
class PagePricing:
    page_index: int
    hits: list[PriceHit] = field(default_factory=list)
    # Set by the post-redaction verifier. None means not yet verified.
    verification_clean: bool | None = None
    residual_tokens: list[str] = field(default_factory=list)


@dataclass
class PageClassification:
    page_index: int  # 0-based, in the combined source PDF
    doc_type: str  # Invoice | Email | BOL | POD | Certificate | Unknown
    header_text: str  # cleaned OCR text of the header region, for audit
    ocr_confidence: float | None  # None for text-layer invoice pages
    page_of: tuple[int, int] | None
    pricing: PagePricing | None = None


@dataclass
class BundleClassification:
    bundle: Bundle
    pages: list[PageClassification]

    @property
    def doc_types(self) -> list[str]:
        return [p.doc_type for p in self.pages]

    @property
    def has_unknown(self) -> bool:
        return any(p.doc_type == "Unknown" for p in self.pages)

    @property
    def low_confidence_pages(self) -> list[int]:
        """1-based source page numbers whose OCR confidence is below threshold."""
        return [
            p.page_index + 1
            for p in self.pages
            if p.ocr_confidence is not None
            and p.ocr_confidence < config.OCR_CONFIDENCE_THRESHOLD
        ]

    def pod_reorder(self, priced_types: frozenset) -> list[int] | None:
        """Corrected page order for this bundle, or None if already correct.

        Multi-page delivery receipts are frequently scanned back-to-front, so
        "Page 2 of 2" lands ahead of "Page 1 of 2". The fix only applies when
        every page in the group carries a well-formed marker and they agree on
        the total; anything less certain is left alone, because reordering on
        a misread marker would scramble a packet that was fine.
        """
        pod_indices: list[int] = []
        pod_page_of: list[tuple[int, int]] = []
        for p in self.pages:
            if p.doc_type in priced_types:
                pod_indices.append(p.page_index)
                pod_page_of.append(p.page_of if p.page_of else (0, 0))

        if len(pod_indices) < 2:
            return None
        if any(po == (0, 0) for po in pod_page_of):
            return None
        if len({po[1] for po in pod_page_of}) != 1:
            return None

        sorted_pairs = sorted(zip(pod_page_of, pod_indices), key=lambda t: t[0][0])
        new_order = [idx for _, idx in sorted_pairs]
        if new_order == pod_indices:
            return None

        original = [p.page_index for p in self.pages]
        positions = [i for i, p in enumerate(self.pages) if p.doc_type in priced_types]
        reordered = list(original)
        for pos, new_idx in zip(positions, new_order):
            reordered[pos] = new_idx
        return reordered


@dataclass
class RunSummary:
    """What a completed run reports to its caller.

    Returned rather than logged-and-reparsed, so the notification layer never
    has to scrape our own log output for counts.
    """

    date: str
    matched: int = 0
    ignored: int = 0
    customer_ready: int = 0
    needs_review: int = 0
    ids_not_found: int = 0
    review_items: list[tuple[str, str]] = field(default_factory=list)
    report_path: str = ""
    redaction_failures: list[str] = field(default_factory=list)
