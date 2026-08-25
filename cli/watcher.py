"""Long-lived file watcher. Fires a run when a complete pair of inputs lands.

Runs on the workstation that has the synced folder, started at login by Task
Scheduler or a launch agent.

Four things here exist because of how shared folders actually behave, and each
one is a bug that happened before it was a feature:

  Stability window   A sync client writes a large PDF in chunks. A watcher
                     that fires on "the file exists" will hand the pipeline a
                     half-written file and get a corrupt-PDF traceback. Both
                     files must hold a steady size before anything starts.

  Retry cooldown     A genuinely bad input fails every time. Without a
                     cooldown the watcher retries it every thirty seconds
                     forever, filling the log and the notification channel.

  Unpaired alert     One file arriving without the other usually means a human
                     forgot the second one. Nothing is wrong with the watcher,
                     so it says so out loud instead of waiting silently.

  Single instance    Two watchers on the same folder will both pass the
                     stability check and both fire on the same PDF. A lock
                     file makes the second one exit.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from notify import teams  # noqa: E402
from redactor import config  # noqa: E402

_THIS_DIR = Path(__file__).resolve().parent

MANIFEST_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_manifest\.xlsx$", re.IGNORECASE)
PACKET_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_packet\.pdf$", re.IGNORECASE)

WATCHER_LOG = "watcher.log"
LOCK_FILE = ".watcher.lock"
RUN_TIMEOUT_SEC = 60 * 60

log = logging.getLogger(__name__)


def setup_logging(base: Path, verbose: bool = False) -> None:
    logs_dir = base / config.LOGS_DIR
    logs_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s: %(message)s")

    rotating = RotatingFileHandler(
        logs_dir / WATCHER_LOG, maxBytes=1_000_000, backupCount=5, encoding="utf-8"
    )
    rotating.setFormatter(fmt)
    root.addHandler(rotating)

    # Mirror to stderr so the service manager captures it too.
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    root.addHandler(stream)


def _process_alive(pid: int) -> bool:
    """Best-effort liveness check for the PID recorded in a lock file."""
    if pid <= 0:
        return False
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)  # signal 0 tests existence without touching the process
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else


class SingleInstance:
    """Lock file holding the owning PID.

    A stale lock, from a watcher the machine rebooted out from under, must not
    keep the replacement from starting. So the PID is checked rather than the
    file's mere existence, and a dead owner's lock is taken over.
    """

    def __init__(self, logs_dir: Path):
        self.path = logs_dir / LOCK_FILE
        self.acquired = False

    def __enter__(self) -> "SingleInstance":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                owner = int(self.path.read_text(encoding="utf-8").strip() or 0)
            except ValueError:
                owner = 0
            if owner and owner != os.getpid() and _process_alive(owner):
                raise RuntimeError(f"Another watcher is running (pid {owner})")
            log.warning("Replacing stale lock from pid %s", owner or "unknown")

        self.path.write_text(str(os.getpid()), encoding="utf-8")
        self.acquired = True
        return self

    def __exit__(self, *exc) -> None:
        if not self.acquired:
            return
        try:
            # Only remove a lock we still own; a takeover may have happened.
            if self.path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                self.path.unlink()
        except OSError:
            pass


def scan(directory: Path, pattern: re.Pattern) -> dict[str, Path]:
    """Map date prefix to path for every correctly named file in a directory."""
    if not directory.exists():
        return {}
    found = {}
    for path in directory.iterdir():
        if not path.is_file():
            continue
        m = pattern.match(path.name)
        if m:
            found[m.group(1)] = path
    return found


def wait_until_stable(paths: list[Path]) -> bool:
    """Block until every path holds its size for the full stability window.

    The clock resets on any change, so a slow sync extends the wait rather
    than defeating it. Returns False if a file disappears mid-wait, which
    happens when someone notices their own mistake and pulls the file.
    """
    try:
        previous = {p: p.stat().st_size for p in paths}
    except FileNotFoundError:
        return False

    elapsed = 0.0
    while elapsed < config.STABILITY_WINDOW_SEC:
        time.sleep(config.STABILITY_POLL_SEC)
        elapsed += config.STABILITY_POLL_SEC
        try:
            current = {p: p.stat().st_size for p in paths}
        except FileNotFoundError:
            return False
        if current != previous:
            log.info("  input still growing, restarting the stability window")
            previous = current
            elapsed = 0.0
    return True


def trigger_run(base: Path, manifest: Path, pdf: Path) -> int:
    """Run the pipeline in a subprocess.

    A subprocess rather than an import: a run that segfaults inside a PDF
    library, or wedges on a pathological page, takes down the child and leaves
    the watcher polling.
    """
    cmd = [
        sys.executable,
        str(_THIS_DIR / "run_pipeline.py"),
        "--base", str(base),
        "--manifest", str(manifest),
        "--pdf", str(pdf),
    ]
    log.info("Triggering run: %s", " ".join(cmd))
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=RUN_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        log.error("Run exceeded %d seconds and was killed", RUN_TIMEOUT_SEC)
        return 124

    if done.stdout:
        log.info("run stdout:\n%s", done.stdout.rstrip())
    if done.stderr:
        # The pipeline logs to stderr, so this is normal output on success.
        log.log(
            logging.INFO if done.returncode == 0 else logging.ERROR,
            "run stderr:\n%s",
            done.stderr.rstrip(),
        )
    log.info("Run returned %d", done.returncode)
    return done.returncode


def watch(base: Path) -> None:
    manifest_dir = base / config.INPUT_MANIFEST_DIR
    packet_dir = base / config.INPUT_PDF_DIR

    failed_at: dict[str, float] = {}
    unpaired_since: dict[str, float] = {}
    already_alerted: set[str] = set()

    log.info(
        "Watching %s, polling every %ds, stability window %ds",
        base,
        config.POLL_INTERVAL_SEC,
        config.STABILITY_WINDOW_SEC,
    )

    while True:
        try:
            manifests = scan(manifest_dir, MANIFEST_RE)
            packets = scan(packet_dir, PACKET_RE)
            paired = set(manifests) & set(packets)

            _check_unpaired(
                manifests, packets, paired, unpaired_since, already_alerted
            )

            for date in sorted(paired):
                cooldown_ends = failed_at.get(date, 0) + config.RETRY_COOLDOWN_SEC
                remaining = cooldown_ends - time.time()
                if remaining > 0:
                    log.debug("%s is in cooldown for another %.0fs", date, remaining)
                    continue

                manifest, packet = manifests[date], packets[date]
                log.info("Complete pair for %s, waiting for size stability", date)
                if not wait_until_stable([manifest, packet]):
                    log.warning("An input vanished during the wait, skipping %s", date)
                    continue

                if trigger_run(base, manifest, packet) == 0:
                    # A successful run archives its own inputs, so the next
                    # poll will not see this date at all.
                    failed_at.pop(date, None)
                else:
                    failed_at[date] = time.time()
                    log.warning(
                        "Run failed; %s will not be retried for %ds",
                        date,
                        config.RETRY_COOLDOWN_SEC,
                    )

        except Exception:
            # The watcher outliving its own bugs is the entire point of it
            # being a daemon. Log the trace and keep polling.
            log.exception("Watch loop raised, continuing")

        time.sleep(config.POLL_INTERVAL_SEC)


def _check_unpaired(manifests, packets, paired, unpaired_since, already_alerted) -> None:
    """Alert once when half a pair sits alone for too long."""
    lonely = (set(manifests) | set(packets)) - paired
    now = time.time()

    for date in lonely:
        first_seen = unpaired_since.setdefault(date, now)
        if now - first_seen < config.UNPAIRED_ALERT_SEC or date in already_alerted:
            continue
        if date in manifests:
            present, missing = manifests[date].name, "packet PDF"
        else:
            present, missing = packets[date].name, "manifest"
        log.warning("%s has been unpaired for %.0fs", date, now - first_seen)
        teams.notify_unpaired(date, present, missing)
        already_alerted.add(date)

    # Forget dates that paired up or were withdrawn, so a later recurrence
    # alerts again rather than being suppressed by old state.
    for date in list(unpaired_since):
        if date not in lonely:
            unpaired_since.pop(date, None)
            already_alerted.discard(date)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default=".", help="Directory holding input/, output/, logs/")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Scan once and exit, skipping the stability wait. For smoke tests.",
    )
    args = parser.parse_args(argv)

    base = Path(args.base).resolve()
    setup_logging(base, verbose=args.verbose)

    if args.once:
        manifests = scan(base / config.INPUT_MANIFEST_DIR, MANIFEST_RE)
        packets = scan(base / config.INPUT_PDF_DIR, PACKET_RE)
        paired = sorted(set(manifests) & set(packets))
        log.info("Complete pairs found: %s", paired or "none")
        if paired:
            date = paired[0]
            return trigger_run(base, manifests[date], packets[date])
        return 0

    try:
        with SingleInstance(base / config.LOGS_DIR):
            watch(base)
    except RuntimeError as e:
        log.error("%s", e)
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
