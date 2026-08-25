# Failure modes

Most of the non-obvious code in this pipeline is a failure wearing a
workaround. This is the list, so the next person to read it knows which
oddities are load-bearing.

Roughly in the order they were hit.

## The manifest that is present, sized, and not a valid file

The manifest lands in a cloud-synced folder. A sync client writes a large file
front to back, and a zip file's index lives at the end. So there is a window
where the file exists, has a plausible size, contains every entry, and no
standard reader will open it, because the index naming those entries has not
arrived.

`openpyxl` raises `BadZipFile` and the run dies.

`manifest.recover_truncated_xlsx` walks the local file headers directly and
rebuilds an archive from whatever entries survived. It logs loudly when it
fires, because the real fix is upstream.

The related trap: recovery must raise rather than return an empty list. An
empty manifest is indistinguishable from a clean day with nothing pending, and
the run would report success on a day it never processed.

## The watcher that fires on a half-written PDF

Same cause, worse symptom. A watcher triggering on "the file exists" hands the
pipeline a PDF that is still downloading, and gets a corrupt-file traceback on
a document that is completely fine thirty seconds later.

Both inputs must hold a steady size for a full stability window before anything
starts, and the clock resets on any change. A slow sync extends the wait rather
than defeating it.

## The bad input that retries forever

A genuinely malformed input fails every attempt. Without a cooldown the watcher
retries every thirty seconds, indefinitely, filling the log and the
notification channel with the same failure.

Failures are recorded per date and suppressed for an hour.

## Two watchers, one PDF

Both pass the stability check. Both fire. Two runs process the same packet and
race each other writing output.

A lock file holding the owning PID prevents the second instance. It checks
whether that PID is alive rather than merely whether the file exists, because a
machine that rebooted out from under the watcher leaves a stale lock, and a
stale lock that blocks the replacement is worse than no lock at all.

## The email that classifies as the document it discusses

Forwarded correspondence quotes the subject line, and the subject line says
"Bill of Lading and delivery receipt". Classified on content, that page is
whichever document type is checked first.

Email rules are checked before everything else.

## The receipt that classifies as a bill of lading

Delivery receipts carry a `Bill of Lading <id>` cross reference in their
header. Bills of lading carry no reverse reference.

That asymmetry is the whole reason the ordering is safe: receipts are checked
first, and the rule that would misfire cannot.

This one matters more than it looks. A misclassified receipt is not a cosmetic
error, it is a page that skips redaction and goes out with rates on it.

## OCR does not read what is printed

A run of real substitutions, all from production scans:

| Printed | Read as |
|---|---|
| `delivery receipt` | `veLivery ReceteT`, `betivery recetpt` |
| `Page 1 of 2` | `Page l of 2`, `Iof`, `\|of` |
| `DELIVERY RECEIPT` | `DELIVERY \|RECEIPT` |

Classification patterns are regex rather than substrings so they tolerate
letter substitution at word edges and punctuation noise. Page markers accept
`l`, `I`, `i`, `L`, and `|` as the digit one.

## The segmentation mode that hides the rate column

Tesseract's default page segmentation (mode 3, automatic) gives up on the
narrow right-hand rate column entirely. The values never enter the token
stream.

This is the worst failure in the list, because it is silent in both directions:
the detector cannot target values it cannot see, and the verifier reading the
page the same way cannot notice they were missed. Everything looks clean.

Mode 6 treats the page as one uniform block and picks them up. The verifier
deliberately runs the same mode as the detector — a verifier that reads the
page differently is not checking the detector's work.

## The fixed rectangle that stops fitting

The first redaction was a rectangle measured off a sample page. It works until
a long shipper block pushes the table down an inch, at which point it covers
white space and the rates print clean underneath it.

The band is now derived per page from the document's own column headers, with a
fallback to the bold title line when the italic column headers fail OCR, and a
refusal when neither is found. The fixed rectangle survives only as an
unconditional backstop layered under the derived one.

## Currency that is not currency

Values that match a currency pattern perfectly and must not be touched:

- `115.00` — declared value per pound on the bill of lading
- `555.019.9000` — a phone number, matching the three-decimal pattern
- `32.60%` — the fuel surcharge rate in the description column
- `009226` — a scale ticket number
- `62701` — a zip code
- `2-19.26` — a date

Detection is scoped to the rate band, which excludes all of them by position.
Bare integers are not matched at all: they collide with class codes, trailer
numbers, and purchase order references that appear on every page. The band
already covers the rate column's integers.

The verifier excludes the three-decimal pattern for the same reason. A verifier
false positive bounces a clean packet into the review queue, which is a real
cost paid for nothing.

## The audit log that records a value that was never on the page

Written the strict way, the currency pattern's integer part (`\d{1,3}` with
thousands grouping) does not match an unseparated four-digit amount. `1520.10`
matches only its tail, `520.10`.

Redaction still fires, so nothing leaks — the rectangle comes from the OCR
word's bounding box, not from the regex match. But the audit log then records
a value that was never printed, and the log is what someone checks the machine
against. OCR drops thousands separators often enough that this is the common
case.

Related: pattern order determines the logged label. With currency checked
before percent, `32.60%` logs as currency while `28.4%` beside it logs as a
percent, because the currency pattern only matches the two-decimal one. Two
identical values, two labels, no reason.

Neither of these is a safety defect. Both make the audit trail wrong, which
defeats the point of having one.

## The receipt scanned back to front

Multi-page delivery receipts arrive with `Page 2 of 2` ahead of `Page 1 of 2`
often enough to be normal rather than exceptional.

Reordering is applied only when every page in the group carries a well-formed
marker and they agree on the total. Anything less certain is left alone:
reordering on a misread marker scrambles a packet that was fine, and the only
evidence available is the marker that was misread.

## Annotations that survive redaction

`apply_redactions` does not remove annotations it did not create. Review boxes
and sticky notes left on a page by whoever handled it earlier pass straight
through into the customer's copy, along with whatever they say.

Existing annotations are stripped before redaction is applied.

## The loose match that finds two shipments

The three matching tiers get progressively looser. A tier-3 tail match can
legitimately match two different manifest entries, and the original
implementation returned the first one it found.

Returning the first is choosing at random, and the outcome is one customer's
paperwork in another customer's packet. Tiers 2 and 3 now refuse to match when
more than one candidate qualifies, and the packet falls through to review.

## The partial file left in the delivered directory

When redaction fails verification, the packet is demoted to review — but a
customer-ready file may already have been written before the failure was
detected.

It is deleted. Two files for one shipment in two directories, one of them
unverified, is exactly the confusion that gets the wrong one sent.

## The archive step that fails after a successful run

Moving inputs to the archive is cleanup, not the job. An archive failure after
a successful run must not report failure, or the watcher retries the whole day
and the customer gets duplicate packets.

It logs a warning naming the files to move by hand, and reports success.
