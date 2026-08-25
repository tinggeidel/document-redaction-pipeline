"""Splitting a combined packet PDF into one bundle per shipment.

The carrier delivers a single PDF containing every shipment's paperwork
concatenated: invoice, forwarded email, bill of lading, delivery receipt,
certificates, then the next shipment's invoice, and so on. Nothing in the file
marks where one shipment ends and the next begins.

The invoice pages do the work. They are the only pages that arrive as real PDF
text rather than a scan, so they can be found without OCR, and every shipment
has exactly one invoice at its head.
"""

from __future__ import annotations

import logging

from pypdf import PdfReader

from .config import CarrierProfile
from .models import Bundle, InvoicePage

log = logging.getLogger(__name__)


def find_invoice_pages(reader: PdfReader, profile: CarrierProfile) -> list[InvoicePage]:
    """Identify invoice pages by their text layer.

    A page qualifies when its extracted text contains both an invoice header
    and a shipment identifier. Scanned pages extract as empty text and fall out
    of this loop without an OCR pass, which is what makes the split cheap.
    """
    found: list[InvoicePage] = []

    for i, page in enumerate(reader.pages):
        try:
            text = page.extract_text() or ""
        except Exception as e:
            # One malformed page should not abort a 400-page packet.
            log.warning("Page %d: text extraction failed: %s", i + 1, e)
            continue

        if not text.strip():
            continue
        if not profile.invoice_header_re.search(text):
            continue

        m = profile.shipment_id_re.search(text)
        if not m:
            continue

        pm = profile.page_of_re.search(text)
        page_of = (int(pm.group(1)), int(pm.group(2))) if pm else None
        found.append(InvoicePage(page_index=i, shipment_id=m.group(1), page_of=page_of))

    return found


def build_bundles(invoice_pages: list[InvoicePage], total_pages: int) -> list[Bundle]:
    """Group invoice pages and their trailing supporting pages into bundles.

    Rules:
      - A bundle starts at an invoice page.
      - It ends where the next bundle starts, or at the end of the file.
      - Consecutive invoice pages sharing a shipment ID are one multi-page
        invoice inside a single bundle, not two bundles. About a quarter of
        invoices run to two pages.

    Everything between one invoice and the next belongs to the earlier
    shipment, which is what makes the scanned pages land in the right packet
    without being identified first.
    """
    bundles: list[Bundle] = []
    i = 0

    while i < len(invoice_pages):
        head = invoice_pages[i]
        j = i + 1

        # Absorb a multi-page invoice: same shipment ID, physically adjacent.
        # Adjacency matters. The same ID reappearing later in the file is a
        # duplicate submission, not a continuation, and starts its own bundle.
        while (
            j < len(invoice_pages)
            and invoice_pages[j].shipment_id == head.shipment_id
            and invoice_pages[j].page_index == invoice_pages[j - 1].page_index + 1
        ):
            j += 1

        end = invoice_pages[j].page_index if j < len(invoice_pages) else total_pages
        bundles.append(
            Bundle(
                shipment_id=head.shipment_id,
                start_page=head.page_index,
                end_page=end,
                invoice_page_indices=[ip.page_index for ip in invoice_pages[i:j]],
            )
        )
        i = j

    return bundles
