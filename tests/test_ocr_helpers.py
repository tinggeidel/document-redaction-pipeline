"""OCR helpers that can be tested without an OCR engine."""

import pytest

from redactor import config
from redactor.ocr import page_of_to_int
from redactor.pricing import _classify_token


class TestPageOfCoercion:
    @pytest.mark.parametrize("raw", ["1", "l", "I", "i", "L", "|"])
    def test_every_observed_substitution_for_one(self, raw):
        # All five letter forms came out of Tesseract reading "Page 1 of 2"
        # off a real scan.
        assert page_of_to_int(raw) == 1

    def test_ordinary_digits_pass_through(self):
        assert page_of_to_int("3") == 3

    def test_unreadable_marker_returns_none(self):
        # None means "no usable marker", which blocks reordering rather than
        # producing a page number out of nothing.
        assert page_of_to_int("???") is None

    def test_empty_returns_none(self):
        assert page_of_to_int("") is None


class TestPageOfPattern:
    @pytest.mark.parametrize(
        "text,expected",
        [("Page 1 of 2", 1), ("page lof2", 1), ("Page I of 3", 1), ("PAGE 2 OF 2", 2)],
    )
    def test_marker_is_found_and_coerced(self, text, expected):
        m = config.PAGE_OF_OCR_RE.search(text)
        assert m is not None
        assert page_of_to_int(m.group(1)) == expected


class TestPricingTokens:
    @pytest.mark.parametrize(
        "token,kind",
        [
            ("401.77", "currency"),
            ("$135.94", "currency"),
            ("1,234.56", "currency"),
            ("-29.96", "neg_currency"),
            ("32.60%", "percent"),
            ("60%", "percent"),
            ("$5846", "dollar_int"),
            ("0.900", "currency3"),
        ],
    )
    def test_recognised_shapes(self, token, kind):
        assert _classify_token(token) == kind

    @pytest.mark.parametrize("token", ["-1520.10", "-1,520.10", "-29.96"])
    def test_negatives_are_labelled_as_negatives(self, token):
        # Written with a strict thousands group, the pattern misses an
        # unseparated four-digit amount and the positive pattern claims its
        # tail instead, logging "520.10" for a value of "-1520.10".
        assert _classify_token(token) == "neg_currency"

    def test_percent_wins_over_currency(self):
        # Both patterns match "32.60%". Without percent first, it is logged as
        # currency while "28.4%" beside it is logged as a percent.
        assert _classify_token("32.60%") == "percent"

    def test_full_amount_is_captured_not_just_the_tail(self):
        # What lands in the audit log has to be what was on the page.
        assert config.CURRENCY_TOKEN_RE.search("1520.10").group() == "1520.10"

    @pytest.mark.parametrize("token", ["FREIGHT", "70", "009226", "62701", ""])
    def test_non_pricing_tokens_are_ignored(self, token):
        # Bare integers are class codes, scale tickets, and zip codes. Matching
        # them would redact the parts of the document the customer needs.
        assert _classify_token(token) is None
