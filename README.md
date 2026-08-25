# Document redaction pipeline

Takes a day's worth of carrier paperwork as one combined PDF, splits it into
per-shipment packets, removes the rate detail from the pages that carry it, and
delivers only the packets it can prove are clean. Everything else goes to a
human.

The work it replaced was someone opening a 400-page PDF every morning, finding
where each shipment's paperwork started and stopped, checking it against a
spreadsheet, and covering up the rate column before sending it on.

## The problem this is actually solving

A freight packet contains a rate table showing what the shipment cost to move.
The customer receives the packet. The customer must not receive the rate table.

That makes this an unusual automation target, because the failure modes are not
symmetric:

- Holding a clean packet costs a reviewer thirty seconds.
- Delivering one unredacted discloses cost structure to the counterparty, and
  cannot be undone once the email is sent.

So every branch in this pipeline resolves doubt the same direction. There is no
path where uncertainty results in delivery. Concretely:

- If OCR confidence on any page is below threshold, the packet is held.
- If any page cannot be classified, the packet is held.
- If the rate column cannot be located with confidence, nothing is written at
  all, rather than a redaction placed at guessed coordinates.
- After redaction, every rate page is re-read from the saved PDF. If a value
  survived, the packet is held.
- If a loose matching rule finds two candidate shipments, it matches neither.

## How it works

```
combined PDF ──► split ──► match ──► classify ──► route ──┬─► customer-ready
                                                          └─► needs-review
```

**Split** finds shipment boundaries without OCR. Invoice pages arrive from the
billing system with a real text layer; scanned pages extract as empty strings.
So the invoices can be found cheaply, and everything between one invoice and
the next belongs to the earlier shipment.

**Match** reconciles the ID on the document against the ID in the manifest,
through three tiers: exact, then normalized (hyphens, leading zeros, trailing
check digit), then tail overlap of at least eight digits. The tier that matched
is recorded on every row of the log, so a reviewer can see whether a packet was
matched with certainty or by inference.

**Classify** OCRs the header of each page in a matched bundle and labels it.
Only matched bundles are classified, which is most of the runtime saved: a
day's packet routinely contains hundreds of pages for shipments nobody asked
for, and the cheap text-layer pass already excluded them.

**Route** applies the redaction and decides where the packet goes.

## Redaction

Two independent mechanisms, because they fail differently.

The **geometric band** is derived per page by locating the rate table's own
column headers, then bounding the region between them and a footer landmark
below the table. It does not depend on any value being read correctly. A fixed
rectangle would be simpler and does work until a long shipper block pushes the
table down an inch, at which point it covers white space and the rates print
clean underneath it.

The **token boxes** come from OCR: every word matching a currency, percent, or
negative-amount pattern inside the band region gets its own rectangle. This
catches values the band's edges clip.

Both are applied with PyMuPDF's `apply_redactions`, which rewrites the content
stream. The values are removed from the file, not covered with a white box that
any PDF editor would lift off.

Then the saved file is re-read and checked. The detector cannot find its own
blind spots by definition, so something else has to look.

### What is removed, and what is not

Removed: everything in the rate column of a delivery receipt. Line-haul rate,
fuel surcharge percentage, discount, total.

Kept: the shipment ID, both addresses, the freight class code, line-item
descriptions, column headers, weights, the signature block, and the delivery
date. A blanked-out receipt is not a redacted document, it is a damaged one,
and the customer will just ask for it again.

Also kept, deliberately: currency-shaped values outside the rate band. Declared
value on the bill of lading, phone numbers whose dots make them look like
amounts. Redacting those would damage a document the customer needs, and the
test suite asserts they survive.

### The configuration decision that matters most

`CarrierProfile.customer_ready_drop_types` controls which page types are
withheld from the customer entirely rather than redacted. It ships empty, and
it cannot be answered from the documents alone.

If the invoice in the packet is the carrier billing **you**, it shows your cost
and belongs in that set. If it is the carrier billing **your customer**
directly, it is their bill and withholding it means sending someone paperwork
with no amount owed on it. Make that decision deliberately before deploying.

## Running it

```bash
pip install -r requirements-dev.txt
```

Tesseract is a separate install: [Windows builds][tess-win], or
`brew install tesseract` / `apt install tesseract-ocr`.

[tess-win]: https://github.com/UB-Mannheim/tesseract/wiki

No real documents are in this repository. Generate a synthetic packet that
exercises every routing branch:

```bash
python tools/make_sample_data.py --base sample --date 2026-01-15
python cli/run_pipeline.py --base sample --no-archive
```

That produces:

```
Manifest entries awaiting a packet: 6
Packet PDF: 21 pages
Invoice pages: 7 across 6 shipments, forming 6 bundles
Classifying 5 matched bundles
Summary for 2026-01-15
  Matched to manifest:      5
  Not requested (skipped):  1
  Requested but not sent:   1
    Awaiting supporting documents              1
    Missing expected document                  1
    Unknown document type                      1
    Multi-page receipts reordered              1
  Delivered to customer:    2
  Held for review:          3
```

Two packets delivered, three held for three different reasons, one bundle
skipped because nobody asked for it, and one manifest entry the carrier never
sent. The sample is built to hit each of those.

### Unattended

`cli/watcher.py` polls the input directories and fires a run when a complete
pair of files lands. Point Task Scheduler or a launch agent at it:

```bash
python cli/watcher.py --base /path/to/working/dir
```

Notifications post to a Teams channel webhook, read from
`notify/teams_webhook.txt` or the `REDACTOR_TEAMS_WEBHOOK` environment
variable. Absent either, notifications are silently skipped, so a developer run
cannot post into a live channel.

## Tests

```bash
python -m pytest tests -q
```

118 tests. The end-to-end suite generates a packet, runs the whole pipeline
including OCR and redaction, then re-reads the delivered PDFs and asserts that
no rate value survived. It skips itself where Tesseract is absent; everything
else runs without it.

That last assertion is deliberately independent of the pipeline's own verifier.
A test that trusted the verifier would only be checking that the code agrees
with itself.

## Adapting to another carrier

Layout lives in `CarrierProfile`; the routing rules do not. A new carrier means
a new profile: the header patterns that identify an invoice, the classification
rules, the anchor words bounding the rate table, and the band coordinates. The
pipeline treats a profile as opaque data.

Expect to re-measure `safety_band_pct` against a handful of that carrier's real
pages. Everything else usually transfers.

## Notes

`docs/design.md` covers the trigger contract, folder layout, and routing rules
in full. `docs/failure-modes.md` documents the failures this design absorbs and
why particular decisions look the way they do — most of the non-obvious code
here is one of those failures wearing a workaround.

Built from a system I designed and ran in production for a logistics operator.
The carrier-specific layout, the real documents, and the operator's data are
not part of this repository; the structure, the routing rules, and the failure
handling are.
