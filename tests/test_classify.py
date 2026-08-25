"""Page classification, and the decision to deliver or hold."""

import pytest

from redactor.classify import classify_text, review_reason
from redactor.config import GENERIC_LTL
from redactor.models import Bundle, BundleClassification, PageClassification, PagePricing

PROFILE = GENERIC_LTL


def page(doc_type: str, index: int = 0, conf: float = 95.0, pricing=None, page_of=None):
    return PageClassification(
        page_index=index,
        doc_type=doc_type,
        header_text="",
        ocr_confidence=conf,
        page_of=page_of,
        pricing=pricing,
    )


def bundle_of(*pages) -> BundleClassification:
    return BundleClassification(
        bundle=Bundle(shipment_id="A", start_page=0, end_page=len(pages)),
        pages=list(pages),
    )


class TestClassifyText:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("DELIVERY RECEIPT", "POD"),
            ("BILL OF LADING", "BOL"),
            ("SHIPPING ORDER", "BOL"),
            ("CERTIFICATE OF WEIGHT", "Certificate"),
            ("Outlook", "Email"),
            ("qqq zzz xxx", "Unknown"),
            ("", "Unknown"),
        ],
    )
    def test_canonical_headers(self, text, expected):
        assert classify_text(text, PROFILE) == expected

    @pytest.mark.parametrize("text", ["veLivery ReceteT", "betivery recetpt", "DELIVERY |RECEIPT"])
    def test_tolerates_ocr_damage_on_receipts(self, text):
        # All three were produced by Tesseract from real scans. A substring
        # match would miss every one of them.
        assert classify_text(text, PROFILE) == "POD"


class TestRuleOrder:
    """Order is load-bearing, not cosmetic. Each of these would misroute if the
    rules were listed in the obvious alphabetical or specificity order."""

    def test_email_quoting_other_document_names_is_still_an_email(self):
        text = "Outlook [ EXTERNAL ] Subject: Bill of Lading and delivery receipt"
        assert classify_text(text, PROFILE) == "Email"

    def test_receipt_referencing_a_bill_of_lading_is_still_a_receipt(self):
        # Delivery receipts carry this cross reference in their header. Bills
        # of lading carry no reverse reference, which is what makes checking
        # receipts first safe.
        text = "DELIVERY RECEIPT Freight Bill 7411250398 Bill of Lading 4000000000001"
        assert classify_text(text, PROFILE) == "POD"


class TestReviewReason:
    def test_complete_packet_is_delivered(self):
        assert review_reason(bundle_of(page("Invoice"), page("BOL"), page("POD")), PROFILE) is None

    def test_certificates_do_not_block_delivery(self):
        packet = bundle_of(page("Invoice"), page("BOL"), page("POD"), page("Certificate"))
        assert review_reason(packet, PROFILE) is None

    def test_invoice_alone_is_awaiting_documents(self):
        assert review_reason(bundle_of(page("Invoice")), PROFILE) == "Awaiting supporting documents"

    def test_invoice_and_email_only_is_still_awaiting(self):
        # Correspondence about a shipment is not evidence of one.
        packet = bundle_of(page("Invoice"), page("Email"))
        assert review_reason(packet, PROFILE) == "Awaiting supporting documents"

    def test_unclassifiable_page_holds_the_packet(self):
        packet = bundle_of(page("Invoice"), page("BOL"), page("POD"), page("Unknown"))
        assert review_reason(packet, PROFILE) == "Unknown document type"

    def test_low_confidence_page_holds_the_packet(self):
        packet = bundle_of(page("Invoice"), page("BOL"), page("POD", conf=40.0))
        assert review_reason(packet, PROFILE) == "Low OCR confidence"

    @pytest.mark.parametrize("present", ["BOL", "POD"])
    def test_either_shipping_document_missing_holds_the_packet(self, present):
        packet = bundle_of(page("Invoice"), page(present))
        assert review_reason(packet, PROFILE) == "Missing expected document"

    def test_text_layer_pages_are_exempt_from_the_confidence_check(self):
        # Invoice pages carry no OCR confidence because they were never OCR'd.
        # Treating None as zero would hold every packet in the system.
        packet = bundle_of(page("Invoice", conf=None), page("BOL"), page("POD"))
        assert review_reason(packet, PROFILE) is None


class TestVerificationFailures:
    def test_residual_pricing_on_a_rate_page_is_reported_as_such(self):
        failed = PagePricing(page_index=2, verification_clean=False, residual_tokens=["401.77"])
        packet = bundle_of(page("Invoice"), page("BOL"), page("POD", 2, pricing=failed))
        assert review_reason(packet, PROFILE) == "Pricing detected, redaction unclear"

    def test_residual_pricing_elsewhere_is_reported_differently(self):
        # A value where the layout said there would be none means the profile
        # does not describe this document, which is a different problem from a
        # redaction that landed slightly wrong.
        failed = PagePricing(page_index=1, verification_clean=False, residual_tokens=["99.00"])
        packet = bundle_of(page("Invoice"), page("BOL", 1, pricing=failed), page("POD", 2))
        assert review_reason(packet, PROFILE) == "Currency pattern in unexpected location"

    def test_a_clean_verification_does_not_hold_the_packet(self):
        clean = PagePricing(page_index=2, verification_clean=True)
        packet = bundle_of(page("Invoice"), page("BOL"), page("POD", 2, pricing=clean))
        assert review_reason(packet, PROFILE) is None

    def test_an_unrun_verification_does_not_hold_the_packet(self):
        # None means "not checked", which is the state during a classify-only
        # run. It must not read as failure.
        unrun = PagePricing(page_index=2, verification_clean=None)
        packet = bundle_of(page("Invoice"), page("BOL"), page("POD", 2, pricing=unrun))
        assert review_reason(packet, PROFILE) is None


class TestPriorityOrder:
    def test_missing_documents_outranks_a_pricing_failure(self):
        # Both conditions hold. The reported reason should be the one that
        # tells the reviewer what to do first.
        failed = PagePricing(page_index=1, verification_clean=False, residual_tokens=["1.00"])
        packet = bundle_of(page("Invoice"), page("POD", 1, pricing=failed))
        assert review_reason(packet, PROFILE) == "Missing expected document"
