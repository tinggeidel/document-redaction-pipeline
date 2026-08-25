"""The processing log: a spreadsheet explaining what the run did and why.

Three sheets, aimed at three questions a reviewer actually asks.

  Bundles  What happened to each shipment, and where did its packet go?
  Pages    Why was that packet held? Which page, and how sure were we?
  Redactions  What exactly was removed, and from where?

Note that the Redactions sheet records the literal values it removed. That is
the point of an audit trail, and it is also why this file is an internal
artifact: the log contains the pricing that the delivered packets do not. It
is written to the logs directory, never to an output directory.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from openpyxl import Workbook

from .config import CarrierProfile
from .models import BundleClassification, MatchResult

_BUNDLE_HEADERS = [
    "Shipment ID",
    "Match Tier",
    "Source Pages",
    "Page Count",
    "Document Types",
    "Destination",
    "Notes",
]
_PAGE_HEADERS = [
    "Shipment ID",
    "Bundle Start",
    "Page",
    "Document Type",
    "OCR Confidence",
    "Page X of Y",
    "Pricing Hits",
    "Verified",
    "Header Text",
]
_REDACTION_HEADERS = [
    "Shipment ID",
    "Source Page",
    "Kind",
    "Text Removed",
    "OCR Confidence",
    "Box (x0,y0,x1,y1 pt)",
]


def _set_widths(sheet, widths: tuple[int, ...]) -> None:
    for i, width in enumerate(widths):
        sheet.column_dimensions[chr(ord("A") + i)].width = width


def _bundle_notes(
    mr: MatchResult,
    bc: BundleClassification | None,
    reason: str,
    profile: CarrierProfile,
) -> str:
    notes: list[str] = []
    # Only worth saying when the ID on the document differs from the manifest,
    # which is exactly when the match was an inference rather than a fact.
    if mr.tier and mr.tier != 1:
        notes.append(f"ID on document: {mr.bundle.shipment_id}")
    if reason:
        notes.append(reason)
    if bc and bc.pod_reorder(profile.priced_page_types):
        notes.append("Multi-page receipt reordered")
    if bc:
        hits = sum(len(p.pricing.hits) for p in bc.pages if p.pricing is not None)
        if hits:
            notes.append(f"{hits} pricing tokens redacted")
    return "; ".join(notes)


def write_report(
    report_path: Path,
    matches: list[MatchResult],
    unmatched_ids: list[str],
    profile: CarrierProfile,
    *,
    pdf_name: str,
    manifest_name: str,
    classifications: dict[int, BundleClassification] | None = None,
    reasons: dict[int, str] | None = None,
    destinations: dict[int, str] | None = None,
) -> Path:
    classifications = classifications or {}
    reasons = reasons or {}
    destinations = destinations or {}

    wb = Workbook()

    sheet = wb.active
    sheet.title = "Bundles"
    sheet.append(["Generated", dt.datetime.now().isoformat(timespec="seconds")])
    sheet.append(["Manifest", manifest_name])
    sheet.append(["Packet PDF", pdf_name])
    sheet.append(["Carrier profile", profile.name])
    sheet.append([])
    sheet.append(_BUNDLE_HEADERS)

    for idx, mr in enumerate(matches):
        bundle = mr.bundle
        pages = f"{bundle.start_page + 1}-{bundle.end_page}"
        bc = classifications.get(idx)

        if mr.matched_id is None:
            # A bundle with no manifest entry is not an error. The carrier
            # sends everything; the manifest decides what we owe a customer.
            sheet.append([
                bundle.shipment_id, "-", pages, bundle.page_count, "",
                "(not requested)", "No manifest entry, skipped",
            ])
            continue

        sheet.append([
            mr.matched_id,
            f"Tier {mr.tier}",
            pages,
            bundle.page_count,
            ", ".join(bc.doc_types) if bc else "",
            destinations.get(idx, "(not written)"),
            _bundle_notes(mr, bc, reasons.get(idx, ""), profile),
        ])

    for shipment_id in unmatched_ids:
        # The other direction: the manifest asked for a packet the carrier did
        # not send. Someone has to chase it, so it goes in the log by name.
        sheet.append([
            shipment_id, "-", "-", "", "", "Not in packet",
            "Manifest entry has no matching bundle",
        ])

    _set_widths(sheet, (18, 10, 14, 12, 34, 22, 60))

    if classifications:
        pages_sheet = wb.create_sheet("Pages")
        pages_sheet.append(_PAGE_HEADERS)
        for idx, mr in enumerate(matches):
            bc = classifications.get(idx)
            if mr.matched_id is None or bc is None:
                continue
            for page in bc.pages:
                verified = ""
                hits = ""
                if page.pricing is not None:
                    hits = str(len(page.pricing.hits))
                    if page.pricing.verification_clean is True:
                        verified = "clean"
                    elif page.pricing.verification_clean is False:
                        verified = "RESIDUAL: " + ",".join(page.pricing.residual_tokens)[:60]
                    else:
                        verified = "not run"
                pages_sheet.append([
                    mr.matched_id,
                    bc.bundle.start_page + 1,
                    page.page_index + 1,
                    page.doc_type,
                    f"{page.ocr_confidence:.1f}" if page.ocr_confidence is not None else "text",
                    f"{page.page_of[0]}/{page.page_of[1]}" if page.page_of else "",
                    hits,
                    verified,
                    page.header_text[:120],
                ])
        _set_widths(pages_sheet, (16, 14, 8, 15, 14, 12, 12, 22, 60))

    redactions = [
        (
            mr.matched_id,
            page.page_index + 1,
            hit.kind,
            hit.text,
            f"{hit.conf:.0f}",
            ",".join(f"{v:.1f}" for v in hit.bbox_pdf),
        )
        for idx, mr in enumerate(matches)
        if mr.matched_id is not None and classifications.get(idx) is not None
        for page in classifications[idx].pages
        if page.pricing is not None
        for hit in page.pricing.hits
    ]
    if redactions:
        red_sheet = wb.create_sheet("Redactions")
        red_sheet.append(_REDACTION_HEADERS)
        for row in redactions:
            red_sheet.append(list(row))
        _set_widths(red_sheet, (16, 14, 14, 16, 14, 36))

    report_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(report_path)
    return report_path
