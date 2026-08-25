"""Full pipeline over a generated packet, including the OCR and redaction path.

Slow, and it needs Tesseract, so it is skipped where the binary is absent
rather than failing. Everything else in the suite runs without it.

The assertion that matters is the last one: after the pipeline says a packet
is deliverable, this re-reads the delivered PDF and confirms the rate values
are actually gone. The pipeline's own verifier makes the same claim, and a
test that trusted it would only be checking that the code agrees with itself.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from redactor import config, ocr, pipeline  # noqa: E402
from tools import make_sample_data  # noqa: E402

pytestmark = pytest.mark.skipif(
    not ocr.tesseract_available(), reason="Tesseract is not installed"
)

DATE = "2026-01-15"

# The values printed into the synthetic rate table. None of these may survive
# into a delivered packet.
RATE_VALUES = ["401.77", "114.10", "485.91", "29.96", "32.60", "28.4"]

# Deliberately present elsewhere on the page, and legitimately visible: a
# declared value on the bill of lading, and a phone number whose dots make it
# look like currency to a naive pattern.
ALLOWED_SURVIVORS = ["115.00", "555.019.9000"]


@pytest.fixture(scope="module")
def completed_run(tmp_path_factory):
    base = tmp_path_factory.mktemp("run")
    packet = base / config.INPUT_PDF_DIR / f"{DATE}_packet.pdf"
    manifest = base / config.INPUT_MANIFEST_DIR / f"{DATE}_manifest.xlsx"

    make_sample_data.build_packet(packet)
    make_sample_data.build_manifest(manifest)

    summary = pipeline.run(
        base,
        manifest_path=manifest,
        pdf_path=packet,
        profile=config.GENERIC_LTL,
    )
    return base, summary


def read_page_text(pdf: Path, page_index: int) -> str:
    words = ocr.word_boxes(ocr.render_page(pdf, page_index), psm="6")
    return " ".join(w["txt"] for w in words)


class TestRouting:
    def test_every_manifest_shipment_present_in_the_packet_was_matched(self, completed_run):
        _, summary = completed_run
        # Five of the six sample shipments are on the manifest; the sixth is
        # deliberately absent from it.
        assert summary.matched == 5

    def test_a_shipment_absent_from_the_manifest_is_skipped(self, completed_run):
        _, summary = completed_run
        assert summary.ignored == 1

    def test_a_manifest_entry_absent_from_the_packet_is_reported(self, completed_run):
        _, summary = completed_run
        assert summary.ids_not_found == 1

    def test_complete_packets_are_delivered(self, completed_run):
        base, _ = completed_run
        delivered = {p.stem for p in (base / config.OUTPUT_CUSTOMER_READY).glob("*.pdf")}
        assert "7411250398" in delivered

    def test_incomplete_packets_are_held(self, completed_run):
        _, summary = completed_run
        held = dict(summary.review_items)
        assert held["7411250412"] == "Awaiting supporting documents"
        assert held["7411250435"] == "Missing expected document"
        assert held["7411250461"] == "Unknown document type"

    def test_held_packets_reach_the_review_directory(self, completed_run):
        base, _ = completed_run
        review = {p.stem for p in (base / config.OUTPUT_NEEDS_REVIEW).glob("*.pdf")}
        # The awaiting-documents packet has nothing but an invoice and an
        # email, both of which the review writer drops, so no file is produced
        # for it. The other two hold real shipping documents.
        assert {"7411250435", "7411250461"} <= review

    def test_no_shipment_lands_in_both_directories(self, completed_run):
        base, _ = completed_run
        delivered = {p.stem for p in (base / config.OUTPUT_CUSTOMER_READY).glob("*.pdf")}
        review = {p.stem for p in (base / config.OUTPUT_NEEDS_REVIEW).glob("*.pdf")}
        assert not (delivered & review)

    def test_a_report_is_written(self, completed_run):
        base, summary = completed_run
        assert Path(summary.report_path).exists()
        assert Path(summary.report_path).parent == base / config.LOGS_DIR


class TestRedaction:
    def test_no_rate_value_survives_in_any_delivered_packet(self, completed_run):
        """The claim the whole system exists to make."""
        base, _ = completed_run
        import pypdf

        leaks = []
        for pdf in sorted((base / config.OUTPUT_CUSTOMER_READY).glob("*.pdf")):
            for i in range(len(pypdf.PdfReader(str(pdf)).pages)):
                text = read_page_text(pdf, i)
                for value in RATE_VALUES:
                    if value in text:
                        leaks.append(f"{pdf.name} page {i + 1}: {value}")
        assert not leaks, "rate values survived redaction: " + "; ".join(leaks)

    def test_the_receipt_remains_a_usable_document(self, completed_run):
        """Redaction has to remove the rates without gutting the page.

        A blanked-out receipt is not a redacted document, it is a damaged one,
        and the customer will ask for it again.
        """
        base, _ = completed_run
        pdf = base / config.OUTPUT_CUSTOMER_READY / "7411250398.pdf"
        text = read_page_text(pdf, 3)  # the delivery receipt

        for expected in [
            "DELIVERY",
            "7411250398",  # the shipment it refers to
            "Northern",  # consignee
            "Springfield",  # shipper city
            "SERVICES",  # signature block
        ]:
            assert expected in text, f"{expected!r} was removed but should not have been"

    def test_currency_outside_the_rate_band_is_left_alone(self, completed_run):
        base, _ = completed_run
        pdf = base / config.OUTPUT_CUSTOMER_READY / "7411250398.pdf"
        bol_text = read_page_text(pdf, 2)
        receipt_text = read_page_text(pdf, 3)
        combined = bol_text + " " + receipt_text
        assert any(s in combined for s in ALLOWED_SURVIVORS), (
            "values outside the rate band were redacted; the band is too wide"
        )


class TestReordering:
    def test_a_reversed_receipt_is_delivered_in_order(self, completed_run):
        base, _ = completed_run
        pdf = base / config.OUTPUT_CUSTOMER_READY / "7411250447.pdf"
        assert pdf.exists(), "the reordered packet should still be deliverable"

        # Pages 4 and 5 are the two receipt pages. After reordering, the one
        # marked "1 of 2" must come first.
        first = read_page_text(pdf, 3)
        second = read_page_text(pdf, 4)
        assert re.search(r"Page\s*[1lI|]\s*of\s*2", first, re.IGNORECASE), first[:120]
        assert re.search(r"Page\s*2\s*of\s*2", second, re.IGNORECASE), second[:120]
