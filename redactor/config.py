"""Tunables and carrier layout profiles.

Everything in this module is a knob. The pipeline logic lives elsewhere and
reads from here, so adapting to a new carrier's document layout means writing
a new `CarrierProfile` rather than editing the pipeline.

That split exists because the first version of this code hardcoded one
carrier's page geometry into the redaction routine, and the next layout we
looked at moved the rate column by about an inch. Layout is data; the routing
rules are not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Folder layout, relative to a run's base directory
# ---------------------------------------------------------------------------

INPUT_MANIFEST_DIR = "input/manifests"
INPUT_PDF_DIR = "input/packets"
INPUT_ARCHIVE_DIR = "input/archive"
OUTPUT_CUSTOMER_READY = "output/customer-ready"
OUTPUT_NEEDS_REVIEW = "output/needs-review"
LOGS_DIR = "logs"

# File naming. Both inputs must share a YYYY-MM-DD prefix before a run fires;
# see docs/design.md, "Trigger".
MANIFEST_SUFFIX = "_manifest.xlsx"
PDF_SUFFIX = "_packet.pdf"
REPORT_SUFFIX = "_ProcessingLog.xlsx"

# ---------------------------------------------------------------------------
# Manifest schema
# ---------------------------------------------------------------------------
# The manifest is a spreadsheet exported from the billing system. Column C is
# a boolean the operator maintains: FALSE means "not yet processed, needs a
# customer-ready packet"; TRUE means skip.
MANIFEST_SHEET = "Shipments"
COL_SHIPMENT_ID = 0
COL_TOTAL_DUE = 1
COL_PROCESSED_FLAG = 2

# ---------------------------------------------------------------------------
# OCR
# ---------------------------------------------------------------------------

# 200 DPI is the accuracy/speed knee for Tesseract on scanned 8.5x11 forms.
# 300 is used only for anchor detection, where a few points of bounding-box
# error translate into a misplaced redaction rectangle.
OCR_RENDER_DPI = 200
ANCHOR_RENDER_DPI = 300

# Only the top of a page is needed to read its title and the "Page X of Y"
# marker in the corner.
OCR_HEADER_TOP_FRACTION = 0.40

# Minimum mean per-word confidence (0-100) for a page classification to be
# trusted. Below this the bundle routes to review rather than being delivered
# on a guess.
OCR_CONFIDENCE_THRESHOLD = 60.0

# ---------------------------------------------------------------------------
# Pricing token patterns
# ---------------------------------------------------------------------------
# These run per OCR word. Tesseract mangles dense rate tables, so the net is
# cast wide and the conservative routing rules downstream absorb the false
# positives. A false positive costs a reviewer thirty seconds; a false
# negative sends a customer the buy rate.

# The integer part is `\d+`, not `\d{1,3}` with grouping. Written the strict
# way, "1520.10" matches only its tail, "520.10". Detection still fires, so
# nothing leaks, but the audit log then records a value that was never on the
# page, and the log is what someone checks the machine against. OCR drops
# thousands separators often enough that this is the common case, not the
# exotic one.
CURRENCY_TOKEN_RE = re.compile(r"\$?\s*\d+(?:,\d{3})*\.\d{2}\b")
PERCENT_TOKEN_RE = re.compile(r"\d+(?:\.\d{1,3})?\s*%")
DOLLAR_INT_RE = re.compile(r"\$\s*\d+")
NEG_CURRENCY_RE = re.compile(r"-\s*\d+(?:,\d{3})*\.\d{2}\b")

# Three-decimal variant catches OCR artifacts on discount ratios ("0.900)",
# "1520.106"). Deliberately NOT used by the verifier: three decimals also
# matches phone numbers like "555.019.9000" that legitimately appear in
# address blocks, and a verifier false positive bounces a clean packet into
# the review queue for no reason.
CURRENCY_3DEC_RE = re.compile(r"\d+(?:,\d{3})*\.\d{3}\b")

# Pad every redaction rectangle by this many PDF points to cover OCR
# bounding-box slop. At 200 DPI, 2pt is about five pixels, a little more than
# the typical sub-character error.
PRICE_REDACT_PAD_PT = 2.0

# "Page X of Y" markers on scanned forms: Tesseract reads the digit 1 as an
# alphabetic character often enough to be worth accepting.
PAGE_OF_OCR_RE = re.compile(r"page\s*([\dlIiL|]+)\s*of\s*(\d+)", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Watcher
# ---------------------------------------------------------------------------

POLL_INTERVAL_SEC = 30
STABILITY_WINDOW_SEC = 60
STABILITY_POLL_SEC = 10
RETRY_COOLDOWN_SEC = 3600
UNPAIRED_ALERT_SEC = 600


@dataclass(frozen=True)
class CarrierProfile:
    """Everything layout-specific about one carrier's document set.

    The pipeline treats a profile as opaque data. Adding a carrier means
    adding a profile and, usually, re-measuring `safety_band_pct` against a
    handful of that carrier's real pages.
    """

    name: str

    # --- Invoice page detection (text layer, not OCR) ---
    # Invoice pages come out of the billing system as real PDF text. Scanned
    # supporting pages extract as empty strings, which separates the two
    # populations without any OCR at all.
    invoice_header_re: re.Pattern
    shipment_id_re: re.Pattern
    page_of_re: re.Pattern

    # --- Page classification ---
    # Ordered; first match wins. See docs/failure-modes.md for why the order
    # is what it is.
    doc_type_rules: tuple[tuple[str, tuple[str, ...]], ...]

    # --- Redaction anchors ---
    # Tier 1: the rate table's own column headers.
    rate_header: str
    charges_header: str
    class_header: str
    # Tier 2: a bold title line that survives OCR when the italic column
    # headers do not, plus the measured offset from it down to the data rows.
    title_tokens: tuple[str, str]
    title_header_offset_pt: float
    median_left_edge_pt: float
    # Footer anchors, tried in order, bounding the bottom of the band.
    footer_anchors: tuple[str, ...]
    left_pad_pt: float

    # --- Geometric backstop ---
    # Fraction of the page rect (x0, y0, x1, y1) covering the rate column.
    # Applied unconditionally on every priced page regardless of what OCR
    # found. Keep it narrow: it is a backstop, not the primary mechanism.
    safety_band_pct: tuple[float, float, float, float]

    # Which classified page types carry pricing that must be redacted.
    priced_page_types: frozenset = field(
        default_factory=lambda: frozenset({"POD"})
    )

    # Page types withheld from the customer entirely, rather than redacted.
    #
    # This is the most consequential line in a profile, and it cannot be
    # answered from the documents alone. It depends on who is billing whom.
    #
    # If the invoice in the packet is the carrier billing *you*, it shows your
    # cost, and it belongs in this set. If it is the carrier billing your
    # customer directly, it is their bill and withholding it means sending
    # someone paperwork with no amount owed on it.
    #
    # The default withholds nothing, which is the right default only when the
    # deployer has actually made this decision. Make it deliberately.
    customer_ready_drop_types: frozenset = field(default_factory=frozenset)

    # Page types withheld from the review queue. Reviewers are internal, so
    # this is about noise rather than disclosure: they can pull the source
    # packet when they need the correspondence.
    review_drop_types: frozenset = field(
        default_factory=lambda: frozenset({"Invoice", "Email"})
    )


# Page classification rules for a conventional LTL carrier packet.
#
# Order matters, and each position was bought with a misrouted document:
#
#   Email first    - forwarded emails quote the phrases "bill of lading" and
#                    "delivery receipt" in their subject lines, and would
#                    otherwise classify as the document they discuss.
#   POD before BOL - delivery receipts carry a "Bill of Lading <id>" cross
#                    reference in their header. BOLs do not carry the reverse
#                    reference, so checking POD first is safe in a way the
#                    opposite order is not.
#
# Patterns are regex rather than substrings so they tolerate OCR letter
# substitution at word edges ("veLivery", "ReceteT") and punctuation noise
# ("DELIVERY |RECEIPT").
_LTL_DOC_TYPE_RULES = (
    ("Email", (
        r"\boutlook\b",
        r"\[\s*external\s*\]",
        r"forwarded\W+message",
    )),
    ("POD", (
        r"delivery\W+receipt",
        r"\w*ivery\W+\w*rece\w*",
    )),
    ("BOL", (
        r"bill\W+of\W+lading",
        r"shipping\W+order",
    )),
    ("Certificate", (
        r"certificate",
    )),
)


GENERIC_LTL = CarrierProfile(
    name="generic-ltl",
    invoice_header_re=re.compile(r"\bINVOICE\b", re.IGNORECASE),
    shipment_id_re=re.compile(r"Freight\s+Bill\s+Number\s+(\d+)", re.IGNORECASE),
    page_of_re=re.compile(r"PAGE\s+(\d+)\s+OF\s+(\d+)", re.IGNORECASE),
    doc_type_rules=_LTL_DOC_TYPE_RULES,
    rate_header="RATE",
    charges_header="CHARGES",
    class_header="CLASS",
    title_tokens=("CARRIER", "PRIORITY"),
    title_header_offset_pt=17.0,
    median_left_edge_pt=485.0,
    footer_anchors=("SERVICES PERFORMED", "ACCESSORIAL", "ADDITIONAL"),
    left_pad_pt=12.0,
    safety_band_pct=(0.7799, 0.4729, 0.9484, 0.6147),
)


PROFILES = {p.name: p for p in (GENERIC_LTL,)}


def get_profile(name: str) -> CarrierProfile:
    try:
        return PROFILES[name]
    except KeyError:
        raise ValueError(
            f"Unknown carrier profile {name!r}. Available: {sorted(PROFILES)}"
        ) from None
