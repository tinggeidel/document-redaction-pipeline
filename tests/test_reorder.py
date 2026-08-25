"""Reordering multi-page delivery receipts scanned back to front."""

from redactor.config import GENERIC_LTL
from redactor.models import Bundle, BundleClassification, PageClassification

PRICED = GENERIC_LTL.priced_page_types


def page(doc_type: str, index: int, page_of=None) -> PageClassification:
    return PageClassification(
        page_index=index,
        doc_type=doc_type,
        header_text="",
        ocr_confidence=95.0,
        page_of=page_of,
    )


def bundle_of(*pages) -> BundleClassification:
    return BundleClassification(
        bundle=Bundle(shipment_id="A", start_page=0, end_page=len(pages)),
        pages=list(pages),
    )


class TestReorder:
    def test_reversed_receipt_pages_are_corrected(self):
        packet = bundle_of(
            page("Invoice", 0),
            page("POD", 1, (2, 2)),
            page("POD", 2, (1, 2)),
        )
        assert packet.pod_reorder(PRICED) == [0, 2, 1]

    def test_correct_order_needs_no_change(self):
        packet = bundle_of(
            page("Invoice", 0),
            page("POD", 1, (1, 2)),
            page("POD", 2, (2, 2)),
        )
        assert packet.pod_reorder(PRICED) is None

    def test_three_pages_out_of_order(self):
        packet = bundle_of(
            page("POD", 0, (3, 3)),
            page("POD", 1, (1, 3)),
            page("POD", 2, (2, 3)),
        )
        assert packet.pod_reorder(PRICED) == [1, 2, 0]

    def test_surrounding_pages_keep_their_positions(self):
        packet = bundle_of(
            page("Invoice", 0),
            page("BOL", 1),
            page("POD", 2, (2, 2)),
            page("POD", 3, (1, 2)),
            page("Certificate", 4),
        )
        assert packet.pod_reorder(PRICED) == [0, 1, 3, 2, 4]


class TestRefusals:
    """Every case where the markers are less than certain, the order stands.

    Reordering on a misread marker scrambles a packet that was fine, and the
    only evidence available is the marker that was misread.
    """

    def test_single_page_receipt_is_left_alone(self):
        packet = bundle_of(page("Invoice", 0), page("POD", 1, (1, 1)))
        assert packet.pod_reorder(PRICED) is None

    def test_a_missing_marker_blocks_reordering(self):
        packet = bundle_of(page("POD", 0, (2, 2)), page("POD", 1, None))
        assert packet.pod_reorder(PRICED) is None

    def test_disagreeing_totals_block_reordering(self):
        # "Page 2 of 2" beside "Page 1 of 3" means at least one marker was
        # misread, or these are two different receipts filed together.
        packet = bundle_of(page("POD", 0, (2, 2)), page("POD", 1, (1, 3)))
        assert packet.pod_reorder(PRICED) is None

    def test_no_receipt_pages_at_all(self):
        packet = bundle_of(page("Invoice", 0), page("BOL", 1))
        assert packet.pod_reorder(PRICED) is None
