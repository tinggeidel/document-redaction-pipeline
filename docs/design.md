# Design

## Inputs

Two files per day, both required, both named with the same date:

```
input/manifests/YYYY-MM-DD_manifest.xlsx
input/packets/YYYY-MM-DD_packet.pdf
```

**The packet** is every shipment's paperwork concatenated into one PDF. Nothing
in the file marks where one shipment ends and the next begins. Per shipment,
in roughly this order: an invoice, sometimes a forwarded email, a bill of
lading, a delivery receipt, sometimes certificates.

Invoice pages carry a real text layer. Everything else is a scan.

**The manifest** is a spreadsheet exported from the billing system. The second
sheet holds shipment ID, amount due, and a boolean the operator maintains.
`FALSE` means a packet is owed. The check is `is False`, not falsy: a blank cell
is not a decision, and treating it as one processes rows nobody marked.

## Trigger

A run fires only when both files for a date are present and have held a steady
size for the stability window.

The pairing is the trigger, not either file alone. A manifest without its
packet would produce a report claiming every shipment is missing; a packet
without its manifest has nothing to reconcile against. Half a day is not a
small version of a day.

## Stages

### 1. Split

Find invoice pages by their text layer: a page qualifies when its extracted
text contains both an invoice header and a shipment identifier. Scanned pages
extract as empty strings and fall out without an OCR pass.

Bundle boundaries: a bundle starts at an invoice page and ends where the next
one starts, or at the end of the file. Consecutive invoice pages sharing a
shipment ID are one multi-page invoice inside a single bundle — about a quarter
of invoices run to two pages.

Adjacency is required for that merge. The same ID reappearing later in the file
is a duplicate submission, not a continuation, and absorbing it would silently
merge two deliveries into one packet.

### 2. Match

Three tiers, tried in order:

| Tier | Rule |
|---|---|
| 1 | Exact, digit for digit |
| 2 | Equal after stripping hyphens, leading zeros, trailing check digit |
| 3 | Tail or substring overlap of at least 8 digits |

Eight digits is the floor because below it a substring match is coincidence:
IDs run 9 to 12 digits, and a shared zip code should not pair two shipments.

Tiers 2 and 3 refuse to match when more than one manifest entry qualifies. The
packet falls through to review instead. Delivering one customer's paperwork to
another is worse than making someone look at it, and the loose tiers are
exactly where that mistake comes from.

The matched tier appears on every row of the log, so inference is visible as
inference.

### 3. Classify

Only matched bundles are classified. This is where the runtime goes, and a
day's packet routinely holds hundreds of pages for shipments nobody requested.

Each non-invoice page is rendered at 200 DPI, its top 40% is OCR'd, and the
resulting text is matched against ordered rules. First match wins:

| Order | Type | Why here |
|---|---|---|
| 1 | Email | Forwarded subject lines quote other document names |
| 2 | POD | Receipts cross-reference a bill of lading; BOLs do not reverse it |
| 3 | BOL | |
| 4 | Certificate | |
| — | Unknown | Nothing matched |

Pages below 60% mean OCR confidence are not trusted regardless of what they
matched.

### 4. Route

A bundle is delivered only if none of these hold:

| Reason | Condition |
|---|---|
| Awaiting supporting documents | Nothing but invoices and emails |
| Unknown document type | Any page unclassifiable |
| Low OCR confidence | Any page below threshold |
| Missing expected document | No bill of lading, or no delivery receipt |
| Pricing detected, redaction unclear | Verifier found residual values on a rate page |
| Currency pattern in unexpected location | Verifier found values elsewhere |

Checked in that order, which affects only which reason is reported, not whether
the packet is held.

The last two are distinct on purpose. Residual pricing on a rate page is a
redaction that did not fully land. Pricing anywhere else means the profile does
not describe this document — a different problem, wanting a different response.

## Redaction

Applied to page types the profile marks as priced. For each one:

1. Locate the rate band by OCR-ing the page and finding its column headers.
   Tier 1 uses the rate table's own headers. Tier 2 falls back to the bold
   title line plus a measured offset, for scans where the italic column headers
   are unreadable. If neither works, stop.
2. Add a redaction rectangle over the band.
3. Add a rectangle over every pricing token detected inside it.
4. `apply_redactions`, which rewrites the content stream. The values leave the
   file rather than being covered.
5. Re-read the saved page and check for survivors.

Strict mode, used for customer-ready output, treats an anchor failure as fatal
and writes nothing. A packet missing one page would look complete enough to
send.

Permissive mode, used for the review queue, leaves the page intact and flags
it. The reviewer needs to see the real page, and they are better equipped than
the pipeline at that point.

## Outputs

```
output/customer-ready/<shipment-id>.pdf   verified clean, deliverable
output/needs-review/<shipment-id>.pdf     held, with a reason
logs/YYYY-MM-DD_ProcessingLog.xlsx        what happened and why
logs/YYYY-MM-DD_RunLog.txt                captured stdout and stderr
```

Nothing is ever overwritten; a collision appends a suffix. An existing file is
someone's earlier output, and the question of which run produced it is one a
person should answer.

### The processing log

Three sheets, aimed at three questions:

- **Bundles** — what happened to each shipment, and where its packet went
- **Pages** — why a packet was held, which page, and how confident the read was
- **Redactions** — what was removed and from where

The Redactions sheet records the literal values removed. That is the point of
an audit trail, and it is also why the log is an internal artifact: it contains
the pricing the delivered packets do not. It is written to `logs/`, never to an
output directory.

## After a run

On success, both inputs move to `input/archive/YYYY-MM-DD/`, so the next poll
does not see them.

On failure, they stay exactly where they are. A failed day should be retryable
by running the command again, without anyone fishing files out of an archive
first.

Archive failure after a successful run is logged, not reported as failure.
Cleanup is not the job, and reporting failure would reprocess the day.
