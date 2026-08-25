"""Writing output packets, with redaction applied.

Two destinations, and the difference between them is the whole design.

`write_customer_ready` is strict. If anything about the redaction is uncertain,
it writes nothing and reports failure. The caller then routes the packet to
review. There is no partial success: a packet either verified clean or it does
not exist.

`write_needs_review` is permissive. It always writes a file, because the point
of the review queue is that a human sees the document. When redaction fails
here the page is left intact and flagged, since a reviewer needs to see what
the machine could not handle.
"""

from __future__ import annotations

import logging
from pathlib import Path

from . import anchors, pricing
from .config import CarrierProfile
from .models import BundleClassification

log = logging.getLogger(__name__)

# Outcome codes returned alongside the ok flag.
ANCHOR_FAILED = "anchor_failed"  # strict mode: nothing written
ANCHOR_FAILED_SOFT = "anchor_failed_soft"  # review mode: written unredacted
VERIFY_FAILED = "verify_failed"  # written, but pricing survived
EMPTY = "empty"  # nothing left after filtering


def _import_fitz():
    """Import PyMuPDF under whichever name this version publishes.

    The package renamed its module from `fitz` to `pymupdf` in 1.24 and the old
    name now emits a deprecation warning on import. Preferring the new name
    keeps the warning out of the log without dropping support for the older
    releases still pinned on plenty of machines.
    """
    try:
        import pymupdf

        return pymupdf
    except ImportError:
        pass
    try:
        import fitz

        return fitz
    except ImportError as e:
        raise RuntimeError("Redaction needs PyMuPDF. Install with: pip install pymupdf") from e


def _unique_path(path: Path) -> Path:
    """Never overwrite. An existing file is someone's earlier output."""
    final = path
    suffix = 1
    while final.exists():
        final = path.with_name(f"{path.stem}__{suffix}{path.suffix}")
        suffix += 1
    return final


def _write_bundle(
    src_pdf: Path,
    bc: BundleClassification,
    out_path: Path,
    profile: CarrierProfile,
    *,
    drop_types: frozenset = frozenset(),
    strict: bool = True,
) -> tuple[bool, str | None]:
    """Assemble one output packet. Shared core of both public writers.

    Returns (ok, reason). `ok` is True only when every priced page was
    redacted and verified clean.
    """
    fitz = _import_fitz()

    reorder = bc.pod_reorder(profile.priced_page_types)
    source_order = reorder if reorder is not None else [p.page_index for p in bc.pages]
    type_by_index = {p.page_index: p.doc_type for p in bc.pages}
    pricing_by_index = {p.page_index: p.pricing for p in bc.pages if p.pricing}

    keep = [i for i in source_order if type_by_index.get(i) not in drop_types]
    if not keep:
        return False, EMPTY

    anchor_soft_failed = False
    src = fitz.open(str(src_pdf))
    out = fitz.open()
    final: Path | None = None

    try:
        for src_index in keep:
            out.insert_pdf(src, from_page=src_index, to_page=src_index)
            page = out[-1]

            if type_by_index.get(src_index) not in profile.priced_page_types:
                continue

            # Strip pre-existing annotations first. Reviewers sometimes leave
            # boxes and notes on these pages, and apply_redactions does not
            # clean up annotations it did not create, so anything left here
            # would survive into the customer's copy.
            for annot in list(page.annots() or []):
                try:
                    page.delete_annot(annot)
                except Exception:
                    pass

            band, diagnostics = anchors.find_redaction_band(page, profile)
            if band is None:
                log.warning(
                    "Anchor detection failed on source page %d: %s",
                    src_index + 1,
                    diagnostics.get("fail_reason"),
                )
                if strict:
                    # Refuse to write anything at all. A packet missing a page
                    # would look complete enough to send.
                    return False, ANCHOR_FAILED
                anchor_soft_failed = True
                continue

            log.debug(
                "Anchor tier %s, left from %s, footer %r",
                diagnostics.get("tier"),
                diagnostics.get("left_source"),
                diagnostics.get("footer_anchor"),
            )

            # The geometric band goes on unconditionally, then the per-token
            # rectangles on top. Two mechanisms with different failure modes:
            # the band does not depend on any value being read correctly, and
            # the token boxes catch pricing that fell outside it.
            page.add_redact_annot(fitz.Rect(*band), fill=(1, 1, 1))

            plan = pricing_by_index.get(src_index)
            if plan is not None:
                for hit in plan.hits:
                    page.add_redact_annot(fitz.Rect(*hit.bbox_pdf), fill=(1, 1, 1))

            # Destructive. Rewrites the content stream so the covered values
            # are gone from the file, not merely hidden behind a white box
            # that any PDF editor would lift off.
            page.apply_redactions()

        out_path.parent.mkdir(parents=True, exist_ok=True)
        final = _unique_path(out_path)
        out.save(str(final), garbage=4, deflate=True)
    finally:
        out.close()
        src.close()

    if anchor_soft_failed:
        # The file is saved with at least one page left intact on purpose.
        # Verification would only report the pricing we chose not to remove.
        return False, ANCHOR_FAILED_SOFT

    all_clean = True
    for position, src_index in enumerate(keep):
        if type_by_index.get(src_index) not in profile.priced_page_types:
            continue

        # Verify every priced page, including ones where the detector found
        # nothing. "No tokens detected" and "no tokens present" are different
        # claims, and only the second one is safe to act on.
        clean, residuals = pricing.verify_page(final, position, profile)
        plan = pricing_by_index.get(src_index)
        if plan is not None:
            plan.verification_clean = clean
            plan.residual_tokens = residuals
        if not clean:
            log.warning(
                "Verification failed at output page %d (source page %d): %r",
                position + 1,
                src_index + 1,
                residuals,
            )
            all_clean = False

    return (True, None) if all_clean else (False, VERIFY_FAILED)


def write_customer_ready(
    src_pdf: Path, bc: BundleClassification, out_path: Path, profile: CarrierProfile
) -> bool:
    """Write a deliverable packet. True only if every priced page verified clean.

    Carries the packet the carrier sent, minus any page type the profile
    withholds outright, with rate values removed from the priced pages. False
    means the caller must route to review instead.
    """
    ok, _ = _write_bundle(
        src_pdf,
        bc,
        out_path,
        profile,
        drop_types=profile.customer_ready_drop_types,
        strict=True,
    )
    return ok


def write_needs_review(
    src_pdf: Path, bc: BundleClassification, out_path: Path, profile: CarrierProfile
) -> tuple[bool, str | None]:
    """Write a packet for a human to look at. Always produces a file.

    Drops whatever the profile marks as review noise, by default invoices and
    emails: the reviewer is checking shipping documents and can pull the source
    packet when they need the correspondence behind them.

    Redaction runs in permissive mode. A page whose band could not be located
    is left as it arrived, and the caller is told, so the reviewer sees the
    real page rather than a blank one.
    """
    return _write_bundle(
        src_pdf,
        bc,
        out_path,
        profile,
        drop_types=profile.review_drop_types,
        strict=False,
    )


def write_raw_bundle(reader, bundle, out_path: Path) -> Path:
    """Copy a bundle's pages verbatim, with no classification or redaction.

    Last-resort fallback for when the redaction path itself raises. The packet
    still reaches the review queue, which is the only property that matters at
    that point.
    """
    from pypdf import PdfWriter

    writer = PdfWriter()
    for page in range(bundle.start_page, bundle.end_page):
        writer.add_page(reader.pages[page])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    final = _unique_path(out_path)
    with final.open("wb") as fh:
        writer.write(fh)
    return final
