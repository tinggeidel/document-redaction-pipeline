"""Matching a document's shipment ID to a manifest entry."""

import pytest

from redactor.matching import match_shipment_id, normalize


class TestNormalize:
    def test_strips_hyphens(self):
        assert normalize("741-125-0398") == "741125039"

    def test_strips_leading_zeros(self):
        assert normalize("0007411250") == "741125"

    def test_drops_check_digit(self):
        assert normalize("7411250398") == "741125039"

    def test_hyphenated_and_plain_forms_agree(self):
        # The whole point: two spellings of one shipment reduce to one value.
        assert normalize("741-125-0398") == normalize("7411250398")

    def test_single_digit_keeps_itself(self):
        # Dropping the check digit from a one-character ID would leave nothing
        # to compare, and empty string equals empty string for every input.
        assert normalize("7") == "7"


class TestTiers:
    def test_exact_match_is_tier_1(self):
        assert match_shipment_id("7411250398", ["7411250398"]) == ("7411250398", 1)

    def test_exact_wins_over_a_looser_candidate(self):
        # Both entries could match under tier 3. The exact one must win, and
        # the ambiguity guard must not fire on a match already settled.
        matched, tier = match_shipment_id(
            "7411250398", ["997411250398", "7411250398"]
        )
        assert (matched, tier) == ("7411250398", 1)

    def test_hyphenated_document_matches_plain_manifest_entry(self):
        assert match_shipment_id("741-125-0398", ["7411250398"]) == ("7411250398", 2)

    def test_zero_padded_manifest_entry_matches(self):
        assert match_shipment_id("7411250398", ["0007411250398"]) == ("0007411250398", 2)

    def test_longer_internal_reference_matches_on_its_tail(self):
        matched, tier = match_shipment_id("7411250398", ["4455667411250398"])
        assert (matched, tier) == ("4455667411250398", 3)

    def test_unmatched_returns_nothing(self):
        assert match_shipment_id("7411250398", ["8000000000"]) == (None, None)

    def test_empty_manifest_returns_nothing(self):
        assert match_shipment_id("7411250398", []) == (None, None)


class TestAmbiguityGuard:
    """A loose rule that matches two entries has identified neither.

    These are the cases that would put one customer's paperwork in another
    customer's packet, so the pipeline declines to choose and lets the packet
    fall through to human review.
    """

    def test_two_normalized_candidates_refuse_to_match(self):
        # Both normalize to the same value: hyphens and a check digit are all
        # that separate them.
        assert match_shipment_id("741-125-0398", ["7411250398", "7411250399"]) == (
            None,
            None,
        )

    def test_two_substring_candidates_refuse_to_match(self):
        assert match_shipment_id(
            "7411250398", ["117411250398", "227411250398"]
        ) == (None, None)

    def test_duplicate_manifest_rows_are_not_ambiguous(self):
        # The same ID listed twice is one shipment, not a choice between two.
        assert match_shipment_id("741-125-0398", ["7411250398", "7411250398"]) == (
            "7411250398",
            2,
        )


class TestOverlapFloor:
    def test_short_ids_do_not_match_on_coincidence(self):
        # Seven digits of overlap is below the floor. Without it, a shared zip
        # code or trailer number would be enough to pair two shipments.
        assert match_shipment_id("1234567", ["991234567"]) == (None, None)

    @pytest.mark.parametrize("manifest_id", ["9912345678", "1234567899"])
    def test_eight_digits_of_overlap_is_enough(self, manifest_id):
        matched, tier = match_shipment_id("12345678", [manifest_id])
        assert tier == 3
        assert matched == manifest_id
