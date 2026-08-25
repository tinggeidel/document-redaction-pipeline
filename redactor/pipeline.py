"""The run itself: split, match, classify, route.

Four passes over the packet, in that order, each narrowing what the next one
has to do.

  1  Split  the combined PDF into per-shipment bundles, from the text layer
  2  Match  each bundle against the manifest, three tiers
  3  Classify  only the matched bundles, since OCR is the expensive step
  4  Route  clean packets to the customer directory, everything else to review

Pass 3 running only on matched bundles is most of the runtime. A day's packet
routinely contains several hundred pages of shipments nobody asked for, and
they cost nothing because the cheap text-layer pass already excluded them.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from pypdf import PdfReader

from . import bundles as bundling
from . import classify as classifying
from . import config, manifest, matching, pricing, report, writer
from .config import CarrierProfile
from .models import BundleClassification, MatchResult, RunSummary

log = logging.getLogger(__name__)

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def paired_date(manifest_path: Path, pdf_path: Path) -> str:
    """The YYYY-MM-DD both inputs must share before a run may start.

    The pairing is the trigger. A manifest without its packet, or a packet
    without its manifest, is a half-delivered day and running on it would
    produce a report claiming every shipment is missing.
    """
    manifest_date = manifest_path.name.removesuffix(config.MANIFEST_SUFFIX)
    pdf_date = pdf_path.name.removesuffix(config.PDF_SUFFIX)

    if not _DATE_RE.fullmatch(manifest_date):
        raise ValueError(f"Manifest name lacks a YYYY-MM-DD prefix: {manifest_path.name}")
    if pdf_date != manifest_date:
        raise ValueError(
            f"Manifest date ({manifest_date}) does not match packet date ({pdf_date}). "
            "Both inputs must share a date prefix."
        )
    return manifest_date


def run(
    base: Path,
    *,
    manifest_path: Path,
    pdf_path: Path,
    profile: CarrierProfile,
    classify: bool = True,
    redact: bool = True,
) -> RunSummary:
    """Process one day's packet. Returns a summary rather than logging counts.

    `classify=False` stops after matching, which is the fast way to check that
    a new packet splits correctly before paying for OCR. `redact=False` adds
    classification but writes no PDFs, for tuning the routing rules against a
    real day's documents without producing deliverables.
    """
    date = paired_date(manifest_path, pdf_path)
    summary = RunSummary(date=date)

    pending_ids = manifest.load_pending_ids(manifest_path)
    log.info("Manifest entries awaiting a packet: %d", len(pending_ids))

    reader = PdfReader(str(pdf_path))
    total_pages = len(reader.pages)
    log.info("Packet PDF: %d pages", total_pages)

    # --- Pass 1: split -----------------------------------------------------
    invoice_pages = bundling.find_invoice_pages(reader, profile)
    invoice_page_set = {ip.page_index for ip in invoice_pages}
    all_bundles = bundling.build_bundles(invoice_pages, total_pages)
    log.info(
        "Invoice pages: %d across %d shipments, forming %d bundles",
        len(invoice_pages),
        len({ip.shipment_id for ip in invoice_pages}),
        len(all_bundles),
    )

    # --- Pass 2: match -----------------------------------------------------
    matches: list[MatchResult] = []
    matched_indices: list[int] = []
    matched_ids: set[str] = set()

    for bundle in all_bundles:
        matched_id, tier = matching.match_shipment_id(bundle.shipment_id, pending_ids)
        matches.append(MatchResult(bundle=bundle, matched_id=matched_id, tier=tier))
        if matched_id is None:
            summary.ignored += 1
            continue
        matched_ids.add(matched_id)
        matched_indices.append(len(matches) - 1)
        summary.matched += 1

    unmatched_ids = [i for i in pending_ids if i not in matched_ids]
    summary.ids_not_found = len(unmatched_ids)

    # --- Pass 3: classify --------------------------------------------------
    classifications: dict[int, BundleClassification] = {}
    reasons: dict[int, str] = {}

    if classify and matched_indices:
        log.info("Classifying %d matched bundles", len(matched_indices))
        for idx in matched_indices:
            bc = classifying.classify_bundle(
                reader,
                pdf_path,
                matches[idx].bundle,
                profile,
                invoice_page_set=invoice_page_set,
                detect_pricing=pricing.detect_pricing if redact else None,
            )
            classifications[idx] = bc
            reason = classifying.review_reason(bc, profile)
            if reason:
                reasons[idx] = reason

    # --- Pass 4: route -----------------------------------------------------
    destinations: dict[int, str] = {}
    customer_dir = base / config.OUTPUT_CUSTOMER_READY
    review_dir = base / config.OUTPUT_NEEDS_REVIEW

    if redact and classify and classifications:
        for idx in matched_indices:
            bc = classifications.get(idx)
            if bc is None:
                continue
            mr = matches[idx]
            review_path = review_dir / f"{mr.matched_id}.pdf"
            customer_path = customer_dir / f"{mr.matched_id}.pdf"

            if idx in reasons:
                _route_to_review(mr, bc, pdf_path, review_path, profile, reasons, idx, reader)
                destinations[idx] = "Needs Review"
                summary.needs_review += 1
                continue

            try:
                clean = writer.write_customer_ready(pdf_path, bc, customer_path, profile)
            except Exception as e:
                log.warning("Customer-ready write failed for %s: %s", mr.matched_id, e)
                clean = False

            if clean:
                destinations[idx] = "Customer Ready"
                summary.customer_ready += 1
                continue

            # Redaction was attempted and could not be vouched for. Decide
            # which failure it was before demoting, because the two mean
            # different things to whoever picks the packet up.
            leaked_off_rate_page = any(
                p.doc_type not in profile.priced_page_types
                and p.pricing is not None
                and p.pricing.verification_clean is False
                for p in bc.pages
            )
            reasons[idx] = (
                "Currency pattern in unexpected location"
                if leaked_off_rate_page
                else "Pricing detected, redaction unclear"
            )
            _route_to_review(mr, bc, pdf_path, review_path, profile, reasons, idx, reader)

            # Remove any partial customer-ready file so there are never two
            # versions of the same shipment in two directories.
            if customer_path.exists():
                try:
                    customer_path.unlink()
                except OSError as e:
                    log.warning("Could not remove partial file %s: %s", customer_path, e)

            destinations[idx] = "Needs Review"
            summary.redaction_failures.append(mr.matched_id or mr.bundle.shipment_id)
            summary.needs_review += 1
    elif classify and classifications:
        summary.needs_review = sum(1 for r in reasons.values() if r)
        for idx in matched_indices:
            destinations[idx] = "Needs Review" if reasons.get(idx) else "(classify only)"
    else:
        for idx in matched_indices:
            destinations[idx] = "(match only)"

    report_path = report.write_report(
        base / config.LOGS_DIR / f"{date}{config.REPORT_SUFFIX}",
        matches,
        unmatched_ids,
        profile,
        pdf_name=pdf_path.name,
        manifest_name=manifest_path.name,
        classifications=classifications if classify else None,
        reasons=reasons,
        destinations=destinations,
    )
    summary.report_path = str(report_path)
    summary.review_items = [
        (matches[idx].matched_id, reasons[idx]) for idx in matched_indices if idx in reasons
    ]

    _log_summary(summary, reasons, classifications, profile)
    return summary


def _route_to_review(
    mr: MatchResult,
    bc: BundleClassification,
    pdf_path: Path,
    review_path: Path,
    profile: CarrierProfile,
    reasons: dict[int, str],
    idx: int,
    reader: PdfReader,
) -> None:
    """Write a packet to the review queue, falling back to a verbatim copy.

    The review queue is the pipeline's safety net, so writing to it must not be
    the thing that fails. If the redaction-aware writer raises, the raw pages
    still go to the reviewer, who at that point is better equipped than we are.
    """
    try:
        ok, failure = writer.write_needs_review(pdf_path, bc, review_path, profile)
    except Exception as e:
        log.warning(
            "Review write failed for %s (%s), falling back to a verbatim copy",
            mr.matched_id,
            e,
        )
        writer.write_raw_bundle(reader, mr.bundle, review_path)
        return

    if not ok and failure == writer.ANCHOR_FAILED_SOFT:
        # The page is in the file unredacted, on purpose. Say so, or the
        # reviewer may assume redaction succeeded and only skim.
        reasons[idx] = f"{reasons.get(idx, 'Held')}; rate area not located, redact by hand"


def _log_summary(summary, reasons, classifications, profile) -> None:
    log.info("Summary for %s", summary.date)
    log.info("  Matched to manifest:      %d", summary.matched)
    log.info("  Not requested (skipped):  %d", summary.ignored)
    log.info("  Requested but not sent:   %d", summary.ids_not_found)

    if classifications:
        tally: dict[str, int] = {}
        for reason in reasons.values():
            tally[reason] = tally.get(reason, 0) + 1
        for reason, count in sorted(tally.items(), key=lambda kv: -kv[1]):
            log.info("    %-42s %d", reason, count)
        reordered = sum(
            1 for bc in classifications.values() if bc.pod_reorder(profile.priced_page_types)
        )
        if reordered:
            log.info("    %-42s %d", "Multi-page receipts reordered", reordered)

    log.info("  Delivered to customer:    %d", summary.customer_ready)
    log.info("  Held for review:          %d", summary.needs_review)
    if summary.redaction_failures:
        log.warning("  Redaction unverified for: %s", ", ".join(summary.redaction_failures))
    log.info("  Report: %s", summary.report_path)
