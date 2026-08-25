"""Matching a bundle's shipment ID against the manifest.

The same shipment is identified differently by the two systems that describe
it. The carrier prints the freight bill number on the invoice; the billing
system exports its own reference. They usually agree. When they do not, they
disagree in a small number of stable ways: a hyphen, leading zeros, a trailing
check digit, or a longer internal number whose tail is the carrier's.

Three tiers, tried in order, each looser than the last. The tier that matched
is recorded on every row of the processing log, so a reviewer can see at a
glance whether a packet was matched with certainty or matched by inference.
"""

from __future__ import annotations

# Below this many digits, a substring match is coincidence rather than
# evidence. Freight bill numbers run 9-12 digits; an 8-digit floor still
# leaves plenty of signal without matching on a shared zip code.
MIN_TIER3_OVERLAP = 8


def normalize(shipment_id: str) -> str:
    """Strip hyphens, then leading zeros, then the trailing check digit."""
    s = shipment_id.replace("-", "")
    s = s.lstrip("0")
    if len(s) > 1:
        s = s[:-1]
    return s


def _tail_overlap(a: str, b: str) -> bool:
    """True if one ID is a tail of, or contained in, the other."""
    longer, shorter = (a, b) if len(a) >= len(b) else (b, a)
    if len(shorter) < MIN_TIER3_OVERLAP:
        return False
    return longer.endswith(shorter) or shorter.endswith(longer) or shorter in longer


def match_shipment_id(
    shipment_id: str, manifest_ids: list[str]
) -> tuple[str | None, int | None]:
    """Return (matched_manifest_id, tier), or (None, None) if unmatched.

    Tier 1  exact, digit for digit
    Tier 2  equal after normalize()
    Tier 3  tail or substring overlap of at least MIN_TIER3_OVERLAP digits

    Tiers 2 and 3 refuse to guess between candidates. If a loose rule matches
    more than one distinct manifest entry the result is no match, which routes
    the packet to human review. Delivering the wrong shipment's paperwork to a
    customer is a worse outcome than making someone look at it, and the loose
    tiers are exactly where that mistake would come from.
    """
    # Tier 1 - exact.
    for candidate in manifest_ids:
        if shipment_id == candidate:
            return candidate, 1

    # Tier 2 - normalized.
    target = normalize(shipment_id)
    if target:
        hits = {c for c in manifest_ids if normalize(c) == target}
        if len(hits) == 1:
            return hits.pop(), 2
        if len(hits) > 1:
            return None, None

    # Tier 3 - tail / substring overlap.
    hits = {c for c in manifest_ids if _tail_overlap(shipment_id, c)}
    if len(hits) == 1:
        return hits.pop(), 3

    return None, None
