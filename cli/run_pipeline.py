"""Single-shot runner: resolve inputs, process them, archive them.

Invoked by hand, or by the watcher when a new pair of files lands. Handles the
three things around the pipeline that the pipeline itself should not know
about: finding today's inputs, notifying, and moving the inputs out of the way
so the next poll does not reprocess them.

Failure policy: if the run raises or reports failure, the inputs stay exactly
where they are. A day that failed should be retryable by running the command
again, without anyone having to fish files out of an archive directory first.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import sys
import time
import traceback
import urllib.parse
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from notify import teams  # noqa: E402
from redactor import config, pipeline  # noqa: E402
from redactor.config import get_profile  # noqa: E402

RUN_LOG_SUFFIX = "_RunLog.txt"

# Above this many held packets, the per-shipment notifications stop being
# useful and start being a wall of text nobody reads.
MAX_INDIVIDUAL_NOTIFICATIONS = 20

log = logging.getLogger(__name__)


def find_inputs(base: Path, manifest: Path | None, pdf: Path | None) -> tuple[Path, Path]:
    """Resolve which manifest and packet to run against.

    Explicit paths win. Otherwise take the newest date present in both input
    directories, so a backlog is worked newest-first and a stuck older pair
    does not block today's run.
    """
    if manifest and pdf:
        return manifest, pdf

    manifest_dir = base / config.INPUT_MANIFEST_DIR
    pdf_dir = base / config.INPUT_PDF_DIR

    manifests = {
        p.name.removesuffix(config.MANIFEST_SUFFIX): p
        for p in manifest_dir.glob(f"*{config.MANIFEST_SUFFIX}")
    }
    pdfs = {
        p.name.removesuffix(config.PDF_SUFFIX): p
        for p in pdf_dir.glob(f"*{config.PDF_SUFFIX}")
    }

    paired = sorted(set(manifests) & set(pdfs))
    if not paired:
        raise FileNotFoundError(
            f"No matching manifest/packet pair in {manifest_dir} and {pdf_dir}"
        )

    date = paired[-1]
    return manifests[date], pdfs[date]


def archive_inputs(base: Path, manifest: Path, pdf: Path, date: str) -> Path:
    """Move both inputs into the dated archive directory.

    Timestamps the name on collision rather than overwriting. Someone
    re-dropping a file with the same name after a successful run is a person
    trying to fix something, and destroying the earlier copy would remove the
    evidence of what was actually processed.
    """
    archive_dir = base / config.INPUT_ARCHIVE_DIR / date
    archive_dir.mkdir(parents=True, exist_ok=True)

    def move(src: Path) -> Path:
        dst = archive_dir / src.name
        if dst.exists():
            dst = archive_dir / f"{src.stem}__{datetime.now():%H%M%S}{src.suffix}"
        shutil.move(str(src), str(dst))
        return dst

    moved_manifest = move(manifest)
    moved_pdf = move(pdf)
    log.info("Archived inputs: %s, %s", moved_manifest.name, moved_pdf.name)
    return archive_dir


def _file_uri(path: Path) -> str:
    """A clickable link to a local file, for the notification card."""
    return "file:///" + urllib.parse.quote(path.as_posix(), safe="/:")


def _attach_run_log(logs_dir: Path, date: str) -> Path:
    logs_dir.mkdir(parents=True, exist_ok=True)
    run_log = logs_dir / f"{date}{RUN_LOG_SUFFIX}"
    handler = logging.FileHandler(run_log, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s: %(message)s"))
    logging.getLogger().addHandler(handler)
    return run_log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default=".", help="Directory holding input/, output/, logs/")
    parser.add_argument("--manifest", help="Explicit manifest path")
    parser.add_argument("--pdf", help="Explicit packet PDF path")
    parser.add_argument("--profile", default="generic-ltl", help="Carrier layout profile")
    parser.add_argument(
        "--no-archive",
        dest="archive",
        action="store_false",
        help="Leave inputs in place after a successful run",
    )
    parser.add_argument(
        "--no-redact",
        dest="redact",
        action="store_false",
        help="Classify and report, but write no PDFs",
    )
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    base = Path(args.base).resolve()
    try:
        manifest_path, pdf_path = find_inputs(
            base,
            Path(args.manifest).resolve() if args.manifest else None,
            Path(args.pdf).resolve() if args.pdf else None,
        )
    except FileNotFoundError as e:
        log.warning("Nothing to process: %s", e)
        return 2  # distinct from a hard failure, so the watcher can tell them apart

    try:
        date = pipeline.paired_date(manifest_path, pdf_path)
    except ValueError as e:
        log.error("Input pair rejected: %s", e)
        return 3

    run_log = _attach_run_log(base / config.LOGS_DIR, date)
    log.info("Run start, date %s", date)
    log.info("  Manifest: %s", manifest_path)
    log.info("  Packet:   %s", pdf_path)
    log.info("  Run log:  %s", run_log)

    teams.notify_start(manifest_path.name, pdf_path.name)

    started = time.time()
    try:
        summary = pipeline.run(
            base,
            manifest_path=manifest_path,
            pdf_path=pdf_path,
            profile=get_profile(args.profile),
            redact=args.redact,
        )
    except Exception as e:
        log.error("Pipeline raised, inputs left in place:\n%s", traceback.format_exc())
        teams.notify_error(date, "Pipeline raised an uncaught exception.", e)
        return 1

    log.info("Finished in %.1fs", time.time() - started)

    teams.notify_complete(
        date,
        matched=summary.matched,
        customer_ready=summary.customer_ready,
        needs_review=summary.needs_review,
        not_found=summary.ids_not_found,
        report_link=_file_uri(Path(summary.report_path)) if summary.report_path else None,
    )
    if len(summary.review_items) <= MAX_INDIVIDUAL_NOTIFICATIONS:
        for shipment_id, reason in summary.review_items:
            teams.notify_held(date, shipment_id, reason)
    else:
        log.info(
            "Skipping per-shipment notifications: %d held, over the cap of %d",
            len(summary.review_items),
            MAX_INDIVIDUAL_NOTIFICATIONS,
        )

    if args.archive:
        try:
            archive_inputs(base, manifest_path, pdf_path, date)
        except OSError:
            # The run succeeded. Failing to tidy up afterwards is not a reason
            # to report failure and have the whole day reprocessed.
            log.warning(
                "Archive step failed; move %s and %s by hand:\n%s",
                manifest_path.name,
                pdf_path.name,
                traceback.format_exc(),
            )
    else:
        log.info("Archive skipped")

    return 0


if __name__ == "__main__":
    sys.exit(main())
