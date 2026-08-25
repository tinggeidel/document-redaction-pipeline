"""Reading the manifest, including the half-synced case."""

import pytest
from openpyxl import Workbook, load_workbook

from redactor import config
from redactor.manifest import load_pending_ids, recover_truncated_xlsx

# Start of a zip central directory entry. Everything from here to the end of
# the file is the index; the entries themselves come before it.
CENTRAL_DIRECTORY_SIG = b"PK\x01\x02"


def write_manifest(path, rows, sheet_name=config.MANIFEST_SHEET):
    wb = Workbook()
    wb.active.title = "Cover"
    sheet = wb.create_sheet(sheet_name)
    sheet.append(["Shipment ID", "Total Due", "Processed"])
    for row in rows:
        sheet.append(list(row))
    wb.save(path)
    return path


class TestLoadPendingIds:
    def test_returns_only_unprocessed_rows(self, tmp_path):
        path = write_manifest(
            tmp_path / "m.xlsx",
            [("7411250398", 100.0, False), ("7411250412", 200.0, True)],
        )
        assert load_pending_ids(path) == ["7411250398"]

    def test_preserves_leading_zeros(self, tmp_path):
        # A round trip through int would drop the padding, and exact matching
        # would then fail for every account that zero-pads.
        path = write_manifest(tmp_path / "m.xlsx", [("0007411250398", 100.0, False)])
        assert load_pending_ids(path) == ["0007411250398"]

    def test_numeric_ids_become_strings(self, tmp_path):
        path = write_manifest(tmp_path / "m.xlsx", [(7411250398, 100.0, False)])
        assert load_pending_ids(path) == ["7411250398"]

    @pytest.mark.parametrize("flag", [None, "", "FALSE", 0])
    def test_only_a_real_false_counts_as_pending(self, tmp_path, flag):
        # A blank cell is not a decision. Treating anything falsy as FALSE
        # would process rows nobody marked, including ones the operator had
        # not looked at yet.
        path = write_manifest(tmp_path / "m.xlsx", [("7411250398", 100.0, flag)])
        assert load_pending_ids(path) == []

    def test_blank_ids_are_skipped(self, tmp_path):
        path = write_manifest(
            tmp_path / "m.xlsx", [(None, 100.0, False), ("7411250398", 100.0, False)]
        )
        assert load_pending_ids(path) == ["7411250398"]

    def test_falls_back_to_the_second_sheet_by_position(self, tmp_path):
        # Some exports name the sheet something else. Position is the more
        # stable contract in practice.
        path = write_manifest(tmp_path / "m.xlsx", [("7411250398", 100.0, False)], "Data")
        assert load_pending_ids(path) == ["7411250398"]

    def test_single_sheet_workbook_is_rejected(self, tmp_path):
        wb = Workbook()
        wb.active.append(["Shipment ID"])
        path = tmp_path / "m.xlsx"
        wb.save(path)
        with pytest.raises(ValueError, match="missing"):
            load_pending_ids(path)


class TestTruncatedRecovery:
    """The failure this exists for: a file that is present, plausibly sized,
    and not a valid archive, because the sync client wrote the front and not
    the back."""

    @staticmethod
    def truncate(path, out):
        data = path.read_bytes()
        cut = data.find(CENTRAL_DIRECTORY_SIG)
        assert cut > 0, "test fixture is not a normal zip"
        out.write_bytes(data[:cut])
        return out

    def test_a_truncated_file_is_genuinely_unreadable(self, tmp_path):
        good = write_manifest(tmp_path / "good.xlsx", [("7411250398", 100.0, False)])
        broken = self.truncate(good, tmp_path / "broken.xlsx")
        with pytest.raises(Exception):
            load_workbook(broken, read_only=True)

    def test_recovery_rebuilds_a_readable_workbook(self, tmp_path):
        good = write_manifest(tmp_path / "good.xlsx", [("7411250398", 100.0, False)])
        broken = self.truncate(good, tmp_path / "broken.xlsx")

        recovered = recover_truncated_xlsx(broken)
        wb = load_workbook(recovered, read_only=True)
        assert config.MANIFEST_SHEET in wb.sheetnames
        wb.close()

    def test_loading_a_truncated_manifest_recovers_transparently(self, tmp_path):
        good = write_manifest(
            tmp_path / "good.xlsx",
            [("7411250398", 100.0, False), ("7411250412", 200.0, False)],
        )
        broken = self.truncate(good, tmp_path / "broken.xlsx")
        assert load_pending_ids(broken) == ["7411250398", "7411250412"]

    def test_unrecoverable_input_raises_rather_than_returning_nothing(self, tmp_path):
        # An empty result would look exactly like "no shipments are pending"
        # and the run would report a clean day that never happened.
        junk = tmp_path / "junk.xlsx"
        junk.write_bytes(b"not a zip file at all")
        with pytest.raises(RuntimeError, match="No recoverable entries"):
            recover_truncated_xlsx(junk)
