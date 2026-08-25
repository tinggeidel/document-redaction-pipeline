"""Grouping invoice pages into per-shipment bundles."""

from redactor.bundles import build_bundles
from redactor.models import InvoicePage


def page(index: int, shipment_id: str, page_of=None) -> InvoicePage:
    return InvoicePage(page_index=index, shipment_id=shipment_id, page_of=page_of)


class TestBoundaries:
    def test_no_invoices_yields_no_bundles(self):
        assert build_bundles([], total_pages=10) == []

    def test_single_shipment_takes_the_whole_file(self):
        bundles = build_bundles([page(0, "A")], total_pages=5)
        assert len(bundles) == 1
        assert (bundles[0].start_page, bundles[0].end_page) == (0, 5)

    def test_bundle_ends_where_the_next_invoice_begins(self):
        bundles = build_bundles([page(0, "A"), page(4, "B")], total_pages=9)
        assert [(b.start_page, b.end_page) for b in bundles] == [(0, 4), (4, 9)]

    def test_scanned_pages_attach_to_the_preceding_invoice(self):
        # Pages 1-3 have no text layer and never appear in the input list.
        # They belong to shipment A because they precede B's invoice.
        bundles = build_bundles([page(0, "A"), page(4, "B")], total_pages=8)
        assert bundles[0].page_count == 4
        assert bundles[1].page_count == 4

    def test_leading_pages_before_the_first_invoice_are_excluded(self):
        # A cover sheet at the front of the file belongs to no shipment.
        bundles = build_bundles([page(2, "A")], total_pages=6)
        assert bundles[0].start_page == 2


class TestMultiPageInvoices:
    def test_adjacent_pages_with_one_id_form_a_single_bundle(self):
        bundles = build_bundles(
            [page(0, "A", (1, 2)), page(1, "A", (2, 2)), page(5, "B")], total_pages=9
        )
        assert len(bundles) == 2
        assert bundles[0].invoice_page_indices == [0, 1]
        assert (bundles[0].start_page, bundles[0].end_page) == (0, 5)

    def test_three_page_invoice_is_absorbed(self):
        bundles = build_bundles(
            [page(0, "A"), page(1, "A"), page(2, "A")], total_pages=4
        )
        assert len(bundles) == 1
        assert bundles[0].invoice_page_indices == [0, 1, 2]

    def test_same_id_reappearing_later_starts_a_new_bundle(self):
        # Not a continuation: a duplicate submission further down the file.
        # Absorbing it would silently merge two separate deliveries and hand
        # the customer one packet where two were owed.
        bundles = build_bundles([page(0, "A"), page(3, "B"), page(6, "A")], total_pages=9)
        assert len(bundles) == 3
        assert [b.shipment_id for b in bundles] == ["A", "B", "A"]

    def test_ids_alternating_without_gaps_stay_separate(self):
        bundles = build_bundles([page(0, "A"), page(1, "B"), page(2, "A")], total_pages=3)
        assert len(bundles) == 3
        assert all(b.page_count == 1 for b in bundles)
