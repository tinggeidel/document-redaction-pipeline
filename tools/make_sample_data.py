"""Generate a synthetic packet PDF and manifest to run the pipeline against.

No real carrier document is in this repository and none should be. This builds
a stand-in with the properties that matter to the pipeline:

  - Invoice pages carry a real text layer, the way a billing system emits them.
  - Every supporting page is rasterized and has no text layer, the way a scan
    arrives. They must be OCR'd, which is the expensive path the pipeline is
    built around.
  - Delivery receipts carry a rate table positioned to match the profile's
    band, with the column headers and footer landmark the anchor stage looks
    for.

The shipments are chosen to exercise each routing branch, not to look
realistic. See SHIPMENTS below for what each one is meant to trigger.

    python tools/make_sample_data.py --base sample --date 2026-01-15
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pymupdf
from openpyxl import Workbook

PAGE_W, PAGE_H = 612.0, 792.0  # US Letter, points
SCAN_DPI = 150  # low enough to look scanned, high enough to OCR reliably

FONT = "helv"
FONT_BOLD = "hebo"


# Each entry is (shipment_id, page_types, note about what it exercises).
# Page types map to the builders below.
SHIPMENTS = [
    ("7411250398", ["invoice", "email", "bol", "pod", "cert"],
     "complete packet, should be delivered"),
    ("7411250412", ["invoice", "email"],
     "no shipping document yet, should be held as awaiting"),
    ("7411250435", ["invoice", "bol"],
     "no delivery receipt, should be held as missing"),
    ("7411250447", ["invoice", "invoice2", "bol", "pod2of2", "pod1of2"],
     "two-page invoice and a reversed two-page receipt, should reorder"),
    ("7411250461", ["invoice", "bol", "pod", "garbage"],
     "unreadable page, should be held as unknown"),
    ("9900000001", ["invoice", "bol", "pod"],
     "not on the manifest, should be skipped entirely"),
]

# On the manifest but absent from the packet, so the report has something to
# report in the other direction.
MISSING_FROM_PACKET = "7411250999"


def _scan_page(out: pymupdf.Document, draw) -> None:
    """Rasterize a drawn page so it arrives with no text layer.

    Builds the page normally in a scratch document, renders it to an image,
    and places that image on the real page. The result is what the pipeline
    actually receives: pixels, not characters.
    """
    scratch = pymupdf.open()
    page = scratch.new_page(width=PAGE_W, height=PAGE_H)
    draw(page)
    pix = page.get_pixmap(dpi=SCAN_DPI)
    scratch.close()

    target = out.new_page(width=PAGE_W, height=PAGE_H)
    target.insert_image(pymupdf.Rect(0, 0, PAGE_W, PAGE_H), stream=pix.tobytes("png"))


def _text_page(out: pymupdf.Document, draw) -> None:
    """A page with a real text layer, the way an invoice arrives."""
    page = out.new_page(width=PAGE_W, height=PAGE_H)
    draw(page)


def invoice(shipment_id: str, page_no: int = 1, total: int = 1):
    def draw(page):
        page.insert_text((72, 90), "INVOICE", fontname=FONT_BOLD, fontsize=22)
        page.insert_text((72, 120), f"PAGE {page_no} OF {total}", fontname=FONT, fontsize=10)
        page.insert_text(
            (72, 150), f"Freight Bill Number {shipment_id}", fontname=FONT, fontsize=11
        )
        page.insert_text((72, 180), "Bill To: Example Manufacturing Co.", fontsize=10)
        page.insert_text((72, 200), "123 Industrial Parkway", fontsize=10)
        page.insert_text((72, 220), "Springfield, IL 62701", fontsize=10)
        page.insert_text((72, 270), "Total Due: $1,284.55", fontname=FONT_BOLD, fontsize=12)
        page.insert_text(
            (72, 320),
            "This page has a text layer and is found without OCR.",
            fontsize=9,
        )

    return draw


def email():
    def draw(page):
        page.insert_text((60, 70), "Outlook", fontname=FONT_BOLD, fontsize=16)
        page.insert_text((60, 100), "[ EXTERNAL ]", fontname=FONT_BOLD, fontsize=13)
        page.insert_text((60, 130), "---------- Forwarded message ----------", fontsize=12)
        page.insert_text((60, 160), "Subject: Bill of Lading and delivery receipt", fontsize=12)
        # The subject line above is the point of this page. It names two other
        # document types, and would classify as one of them if the email rules
        # were not checked first.
        page.insert_text((60, 190), "From: dispatch@example-carrier.test", fontsize=12)
        page.insert_text((60, 230), "Paperwork for the shipment is attached.", fontsize=12)

    return draw


def bol(shipment_id: str):
    def draw(page):
        page.insert_text((60, 80), "BILL OF LADING", fontname=FONT_BOLD, fontsize=20)
        page.insert_text((60, 120), f"Reference {shipment_id}", fontsize=13)
        page.insert_text((60, 160), "Shipper: Example Manufacturing Co.", fontsize=12)
        page.insert_text((60, 185), "Consignee: Northern Supply Depot", fontsize=12)
        page.insert_text((60, 230), "Pieces: 6      Weight: 4,120 LBS", fontsize=12)
        # A currency-shaped number on a page that carries no pricing. The
        # verifier must not treat this as a leak, or every packet with a
        # declared value would be held.
        page.insert_text((60, 260), "Declared Value: 115.00 per pound", fontsize=12)

    return draw


def pod(shipment_id: str, page_no: int = 1, total: int = 1):
    """A delivery receipt with a rate table where the profile expects one."""

    def draw(page):
        page.insert_text((60, 80), "DELIVERY RECEIPT", fontname=FONT_BOLD, fontsize=20)
        page.insert_text((430, 80), f"Page {page_no} of {total}", fontsize=11)

        # Tier 2 anchor: the bold title line, which survives a bad scan when
        # the italic column headers do not.
        page.insert_text((380, 130), "CARRIER FREIGHT PRIORITY", fontname=FONT_BOLD, fontsize=13)

        page.insert_text((60, 130), f"Freight Bill {shipment_id}", fontsize=11)
        page.insert_text((60, 155), "Bill of Lading 4000000000001", fontsize=11)
        # That cross reference is why delivery receipts are classified before
        # bills of lading. Reverse the order and this page becomes a BOL.

        page.insert_text((60, 200), "Shipper: Example Manufacturing Co.", fontsize=11)
        page.insert_text((60, 222), "123 Industrial Parkway", fontsize=11)
        page.insert_text((60, 244), "Springfield, IL 62701", fontsize=11)
        page.insert_text((60, 266), "Phone: 555.019.9000", fontsize=11)
        # Three dots and digits: matches the three-decimal currency pattern.
        # It sits outside the rate band, which is what keeps it out of the
        # detector, and it is why the verifier does not use that pattern.

        page.insert_text((60, 310), "Consignee: Northern Supply Depot", fontsize=11)
        page.insert_text((60, 332), "88 Receiving Way", fontsize=11)

        # Tier 1 anchors: the rate table's own column headers.
        page.insert_text((430, 355), "CLASS", fontname=FONT_BOLD, fontsize=10)
        page.insert_text((487, 355), "RATE", fontname=FONT_BOLD, fontsize=10)
        page.insert_text((527, 355), "CHARGES", fontname=FONT_BOLD, fontsize=10)

        # The values themselves, inside the profile's band.
        page.insert_text((60, 392), "FAK 70 GENERAL FREIGHT", fontsize=10)
        page.insert_text((430, 392), "70", fontsize=10)
        page.insert_text((487, 392), "32.60", fontsize=10)
        page.insert_text((527, 392), "401.77", fontsize=10)

        page.insert_text((60, 420), "FUEL SURCHARGE", fontsize=10)
        page.insert_text((487, 420), "28.4%", fontsize=10)
        page.insert_text((527, 420), "114.10", fontsize=10)

        page.insert_text((60, 448), "DISCOUNT", fontsize=10)
        page.insert_text((527, 448), "-29.96", fontsize=10)

        page.insert_text((430, 476), "TOTAL", fontname=FONT_BOLD, fontsize=10)
        page.insert_text((527, 476), "485.91", fontname=FONT_BOLD, fontsize=10)

        # Footer landmark, bounding the bottom of the band.
        page.insert_text((60, 545), "SERVICES PERFORMED", fontname=FONT_BOLD, fontsize=11)
        page.insert_text((60, 575), "Delivered in good condition.", fontsize=10)
        page.insert_text((60, 600), "Signature: ______________________", fontsize=10)
        page.insert_text((60, 625), "Date: 02-19-26", fontsize=10)

    return draw


def cert():
    def draw(page):
        page.insert_text((60, 90), "CERTIFICATE OF WEIGHT", fontname=FONT_BOLD, fontsize=18)
        page.insert_text((60, 140), "Certified gross weight: 4,120 LBS", fontsize=12)
        page.insert_text((60, 170), "Scale ticket 009226", fontsize=12)

    return draw


def garbage():
    """A page that classifies as nothing.

    Every real packet eventually contains one: a fax cover sheet, a blank
    separator, a page scanned upside down. The pipeline cannot label it, so
    the packet must be held rather than delivered on the assumption that an
    unrecognised page is harmless.
    """

    def draw(page):
        page.insert_text((60, 300), "~~~~~~~~~~~~~~~~", fontsize=24)
        page.insert_text((60, 340), "zzz qqq xxx", fontsize=24)

    return draw


BUILDERS = {
    "invoice": (_text_page, lambda sid: invoice(sid, 1, 1)),
    "invoice2": (_text_page, lambda sid: invoice(sid, 2, 2)),
    "email": (_scan_page, lambda sid: email()),
    "bol": (_scan_page, lambda sid: bol(sid)),
    "pod": (_scan_page, lambda sid: pod(sid, 1, 1)),
    "pod1of2": (_scan_page, lambda sid: pod(sid, 1, 2)),
    "pod2of2": (_scan_page, lambda sid: pod(sid, 2, 2)),
    "cert": (_scan_page, lambda sid: cert()),
    "garbage": (_scan_page, lambda sid: garbage()),
}


def build_packet(path: Path) -> None:
    doc = pymupdf.open()
    for shipment_id, page_types, _note in SHIPMENTS:
        for page_type in page_types:
            if page_type == "invoice" and "invoice2" in page_types:
                # A two-page invoice: page 1 of 2, then page 2 of 2, adjacent.
                _text_page(doc, invoice(shipment_id, 1, 2))
                continue
            emit, make = BUILDERS[page_type]
            emit(doc, make(shipment_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    doc.close()


def build_manifest(path: Path) -> None:
    wb = Workbook()
    wb.active.title = "Cover"
    wb.active["A1"] = "Synthetic manifest for testing. Contains no real data."

    sheet = wb.create_sheet("Shipments")
    sheet.append(["Shipment ID", "Total Due", "Processed"])
    for shipment_id, _pages, _note in SHIPMENTS:
        if shipment_id == "9900000001":
            continue  # deliberately absent, so the packet has an extra bundle
        sheet.append([shipment_id, 1284.55, False])
    sheet.append([MISSING_FROM_PACKET, 640.00, False])
    # An already-processed row, which must be ignored rather than reprocessed.
    sheet.append(["7411250100", 220.00, True])

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="sample", help="Directory to build into")
    parser.add_argument("--date", default="2026-01-15", help="Date prefix for both files")
    args = parser.parse_args()

    base = Path(args.base)
    packet = base / "input" / "packets" / f"{args.date}_packet.pdf"
    manifest = base / "input" / "manifests" / f"{args.date}_manifest.xlsx"

    build_packet(packet)
    build_manifest(manifest)

    print(f"Packet:   {packet}")
    print(f"Manifest: {manifest}")
    print()
    print("Shipments in this sample:")
    for shipment_id, pages, note in SHIPMENTS:
        print(f"  {shipment_id}  {len(pages):>2} pages  {note}")
    print(f"  {MISSING_FROM_PACKET}  on the manifest, absent from the packet")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
