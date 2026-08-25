"""Reading the shipment manifest, including from a half-synced file.

The manifest arrives in a cloud-synced folder. Roughly once a month it would
arrive as a file that exists, has a plausible size, and is not a valid zip
archive, because the sync client had written the front of it and not yet the
back. openpyxl raises BadZipFile and the run dies at 3am.

`recover_truncated_xlsx` handles that case by walking the local file headers
directly. It is a recovery path, not a substitute for a correctly synced file,
and it says so loudly in the log when it fires.
"""

from __future__ import annotations

import logging
import struct
import tempfile
import zipfile
import zlib
from pathlib import Path

from openpyxl import load_workbook

from . import config

log = logging.getLogger(__name__)

# Local file header signature in the zip spec.
_LOCAL_HEADER_SIG = b"PK\x03\x04"
_LOCAL_HEADER_LEN = 30
_DEFLATE = 8


def recover_truncated_xlsx(path: Path) -> Path:
    """Rebuild a zip-valid copy of an .xlsx with a missing central directory.

    A zip file's index lives at the end. When a sync client delivers the file
    front-first, every entry may be present while the index that names them is
    not, and no standard reader will touch it. This walks the file looking for
    local file headers, decompresses each entry it can, and writes a fresh
    archive containing whatever survived.

    Returns the path to the recovered copy. Raises if nothing is recoverable.
    """
    data = path.read_bytes()
    entries: list[tuple[str, bytes]] = []
    i = 0

    while i < len(data):
        sig_pos = data.find(_LOCAL_HEADER_SIG, i)
        if sig_pos == -1 or sig_pos + _LOCAL_HEADER_LEN > len(data):
            break

        hdr = data[sig_pos:sig_pos + _LOCAL_HEADER_LEN]
        (_, _, _, method, _, _, _, csize, _, nlen, elen) = struct.unpack("<IHHHHHIIIHH", hdr)
        name = data[sig_pos + _LOCAL_HEADER_LEN:sig_pos + _LOCAL_HEADER_LEN + nlen].decode(
            "utf-8", errors="replace"
        )
        content_start = sig_pos + _LOCAL_HEADER_LEN + nlen + elen
        content_end = content_start + csize

        if content_end > len(data):
            # This is the entry the sync was in the middle of writing.
            log.warning("Recovery: entry %r is truncated, skipping", name)
            i = sig_pos + 4
            continue

        content = data[content_start:content_end]
        if method == _DEFLATE:
            try:
                content = zlib.decompress(content, -15)
            except zlib.error as e:
                log.warning("Recovery: could not decompress %r: %s", name, e)
                i = content_end
                continue

        entries.append((name, content))
        i = content_end

    if not entries:
        raise RuntimeError(f"No recoverable entries in {path}")

    fd = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    fd.close()
    out_path = Path(fd.name)
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in entries:
            z.writestr(name, content)
    return out_path


def _open_workbook(path: Path):
    try:
        return load_workbook(path, data_only=True, read_only=True)
    except Exception as e:  # includes BadZipFile
        log.warning(
            "Manifest could not be opened normally (%s: %s). Attempting recovery "
            "from local zip headers. The file should be re-saved at the source "
            "rather than relying on this path.",
            type(e).__name__,
            e,
        )
        return load_workbook(recover_truncated_xlsx(path), data_only=True, read_only=True)


def load_pending_ids(manifest_path: Path) -> list[str]:
    """Return shipment IDs whose processed-flag column is FALSE.

    IDs stay strings throughout the pipeline. Some carriers zero-pad them, and
    a round trip through int would silently drop the padding and break exact
    matching for exactly the accounts that use it.
    """
    wb = _open_workbook(manifest_path)
    try:
        if config.MANIFEST_SHEET in wb.sheetnames:
            ws = wb[config.MANIFEST_SHEET]
        elif len(wb.sheetnames) >= 2:
            # Some exports name the sheet by position rather than title.
            ws = wb[wb.sheetnames[1]]
        else:
            raise ValueError(
                f"Manifest is missing the {config.MANIFEST_SHEET!r} sheet "
                f"(found: {wb.sheetnames})"
            )

        pending: list[str] = []
        for row_num, row in enumerate(ws.iter_rows(values_only=True), start=1):
            if row_num == 1:  # header
                continue
            if row is None or len(row) <= config.COL_PROCESSED_FLAG:
                continue
            shipment_id = row[config.COL_SHIPMENT_ID]
            flag = row[config.COL_PROCESSED_FLAG]
            if shipment_id is None:
                continue
            # Explicitly `is False`, not falsy: a blank cell is not a decision,
            # and treating it as one would process rows nobody marked.
            if flag is False:
                pending.append(str(shipment_id).strip())
        return pending
    finally:
        wb.close()
