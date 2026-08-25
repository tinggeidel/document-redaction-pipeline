"""Locating the rate column on a delivery receipt, by reading its headers.

The naive approach is a fixed rectangle: measure where the rate column sits on
a sample page, cover that region on every page. It works until a shipper block
runs long and pushes the table down an inch, at which point the rectangle
covers white space and the rates print clean underneath it.

So the band is derived per page from the document's own column headers.

  Tier 1  The rate table headers are legible. Bound the band between them and
          a footer landmark below the table.
  Tier 2  The italic column headers failed OCR, which happens on soft scans.
          Fall back to the bold title line, which survives almost anything,
          plus a measured offset down to the data rows.
  Neither Return None. The caller holds the packet.

That last line is the important one. A redaction routine that cannot find its
target must not fall back to guessing at coordinates, because the failure is
silent and the artifact goes to a customer.
"""

from __future__ import annotations

import logging

from . import config, ocr
from .config import CarrierProfile

log = logging.getLogger(__name__)

# Confidence floors, loosest for the word we most expect to be mangled.
_CONF_RATE = 50.0
_CONF_ROW = 40.0
_CONF_TITLE = 60.0

# The rate column lives on the right half of the page, in its upper portion.
# Constraining candidates this way stops a stray "RATE" in body text from
# anchoring the band.
_RIGHT_HALF = 0.55
_UPPER_PORTION = 0.55

# Vertical clearance between the header row and where a footer anchor may
# legitimately appear, in pixels at anchor render DPI.
_FOOTER_CLEARANCE_PX = 80
_FOOTER_FAR_CLEARANCE_PX = 120

_BAND_PAD_PX = 5


def _norm(word: str) -> str:
    return word.upper().strip(":.,")


def find_footer(words: list[dict], below_y: float, profile: CarrierProfile) -> dict | None:
    """Find the landmark that bounds the bottom of the rate band.

    Tried in the profile's order. The first anchor is a two-word phrase and is
    matched as an adjacency rather than two independent hits, because each word
    on its own appears elsewhere on the page.
    """
    primary, *fallbacks = profile.footer_anchors

    if " " in primary:
        first, second = primary.split(" ", 1)
        for candidate in [
            w for w in words
            if _norm(w["txt"]) == first and w["conf"] >= _CONF_ROW and w["y0"] > below_y
        ]:
            mid = (candidate["y0"] + candidate["y1"]) / 2
            tol = max(12, candidate["h"] * 1.5)
            adjacent = any(
                _norm(w["txt"]) == second
                and w["conf"] >= _CONF_ROW
                and w["x0"] >= candidate["x1"] - 5
                and abs((w["y0"] + w["y1"]) / 2 - mid) <= tol
                for w in words
            )
            if adjacent:
                return candidate
        fallbacks = list(profile.footer_anchors[1:])

    for i, anchor in enumerate(fallbacks):
        # The last fallback is the weakest signal, so it is only trusted well
        # below the header row where it cannot be part of the table itself.
        clearance = _FOOTER_FAR_CLEARANCE_PX if i == len(fallbacks) - 1 else 0
        hits = [
            w for w in words
            if _norm(w["txt"]) == anchor
            and w["conf"] >= _CONF_ROW
            and w["y0"] > below_y + clearance
        ]
        if hits:
            # Weakest anchor: take the lowest occurrence. Others: the highest,
            # since the band should stop at the first thing below the table.
            return max(hits, key=lambda w: w["y0"]) if clearance else min(
                hits, key=lambda w: w["y0"]
            )

    return None


def find_redaction_band(
    page, profile: CarrierProfile
) -> tuple[tuple[float, float, float, float] | None, dict]:
    """Locate the rate band on a page. Returns (band_in_points, diagnostics).

    A None band means the caller must not deliver this page. The diagnostics
    dict carries `fail_reason` in that case, and the tier and landmarks used
    when it succeeds, so a misplaced band can be explained after the fact
    instead of re-derived.
    """
    image = ocr.render_fitz_page(page)
    iw, ih = image.size
    scale_x = page.rect.width / iw
    scale_y = page.rect.height / ih

    # Sparse-text mode: these are isolated header words, not a block.
    words = ocr.word_boxes(image, psm="11")

    # Each tier returns None to mean "not my case, try the next one", or a
    # (band, diagnostics) pair. A pair whose band is None is a definite
    # failure, not a pass: the tier recognised the layout and still could not
    # bound the band, so a looser tier would only be guessing.
    for tier in (_tier1, _tier2):
        result = tier(words, profile, iw, ih, scale_x, scale_y)
        if result is not None:
            return result

    return None, {"fail_reason": "no anchors found in either tier"}


def _tier1(words, profile, iw, ih, scale_x, scale_y):
    """Bound the band using the rate table's own column headers."""
    rate_candidates = [
        w for w in words
        if _norm(w["txt"]) == profile.rate_header
        and w["conf"] >= _CONF_RATE
        and w["x0"] > iw * _RIGHT_HALF
        and w["y0"] < ih * _UPPER_PORTION
    ]
    if not rate_candidates:
        return None

    rate = max(rate_candidates, key=lambda w: w["conf"])
    rate_mid = (rate["y0"] + rate["y1"]) / 2
    row_tol = max(20, rate["h"] * 2)

    charges = [
        w for w in words
        if _norm(w["txt"]) == profile.charges_header
        and w["conf"] >= _CONF_ROW
        and w["x0"] > rate["x1"]
        and abs((w["y0"] + w["y1"]) / 2 - rate_mid) <= row_tol
    ]
    if not charges:
        return None
    charges = min(charges, key=lambda w: w["x0"])

    # Left edge: split the gap between the previous column and this one when
    # the previous column header is readable. Falling back to a fixed pad off
    # the rate header risks clipping the class code, which the customer is
    # entitled to see.
    class_hits = [
        w for w in words
        if _norm(w["txt"]) == profile.class_header
        and w["conf"] >= _CONF_ROW
        and w["x1"] < rate["x0"]
        and abs((w["y0"] + w["y1"]) / 2 - rate_mid) <= row_tol
    ]
    if class_hits:
        class_box = max(class_hits, key=lambda w: w["x1"])
        left_px = int((class_box["x1"] + rate["x0"]) / 2)
        left_source = "midpoint between class and rate headers"
    else:
        pad_px = int(round(config.ANCHOR_RENDER_DPI * profile.left_pad_pt / 72.0))
        left_px = max(0, rate["x0"] - pad_px)
        left_source = f"rate header minus {profile.left_pad_pt:.0f}pt"

    footer = find_footer(words, rate["y1"] + _FOOTER_CLEARANCE_PX, profile)
    if footer is None:
        return None, {"fail_reason": "tier 1: no footer anchor below the rate header"}

    band = (
        left_px * scale_x,
        (max(rate["y1"], charges["y1"]) + _BAND_PAD_PX) * scale_y,
        max(charges["x1"] + 3, iw) * scale_x,
        (footer["y0"] - _BAND_PAD_PX) * scale_y,
    )
    return band, {
        "tier": 1,
        "left_source": left_source,
        "footer_anchor": footer["txt"],
        "band_pt": band,
        "image_size": (iw, ih),
    }


def _tier2(words, profile, iw, ih, scale_x, scale_y):
    """Fall back to the bold title line when the column headers were unreadable."""
    first_token, second_token = profile.title_tokens

    first_hits = [
        w for w in words
        if _norm(w["txt"]) == first_token
        and w["conf"] >= _CONF_TITLE
        and w["x0"] > iw * _RIGHT_HALF
        and w["y0"] < ih * _UPPER_PORTION
    ]
    second_hits = [
        w for w in words
        if _norm(w["txt"]).startswith(second_token[:7])
        and w["conf"] >= _CONF_RATE
        and w["x0"] > iw * _RIGHT_HALF
        and w["y0"] < ih * _UPPER_PORTION
    ]
    if not (first_hits and second_hits):
        return None

    first = max(first_hits, key=lambda w: w["conf"])
    first_mid = (first["y0"] + first["y1"]) / 2
    tol = max(20, first["h"] * 2)
    same_row = [
        w for w in second_hits
        if abs((w["y0"] + w["y1"]) / 2 - first_mid) <= tol and w["x0"] > first["x1"]
    ]
    if not same_row:
        return None
    second = max(same_row, key=lambda w: w["x1"])

    footer = find_footer(words, second["y1"] + _FOOTER_CLEARANCE_PX, profile)
    if footer is None:
        return None, {"fail_reason": "tier 2: no footer anchor below the title"}

    # Measured offset: the column header row sits about 16pt below the title
    # and the first data row about 17pt. Using 17 keeps the header labels
    # visible while covering the values, which reads as a deliberate redaction
    # rather than a printing fault.
    offset_px = int(round(config.ANCHOR_RENDER_DPI * profile.title_header_offset_pt / 72.0))
    band = (
        profile.median_left_edge_pt,
        (second["y1"] + offset_px) * scale_y,
        iw * scale_x,
        (footer["y0"] - _BAND_PAD_PX) * scale_y,
    )
    return band, {
        "tier": 2,
        "left_source": f"profile median {profile.median_left_edge_pt}pt",
        "footer_anchor": footer["txt"],
        "band_pt": band,
        "image_size": (iw, ih),
    }
