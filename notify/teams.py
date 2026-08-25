"""Chat notifications, posted to a Teams channel webhook.

Standard library only. This runs on a workstation somebody else administers,
and every dependency is a thing that can be missing on the morning it matters.

Two rules govern this module:

  Never fail the caller.  Every function here is best effort. A pipeline run
  that redacted forty packets correctly has succeeded, whether or not the chat
  service accepted a card about it. Errors are logged and swallowed.

  Never hold the secret.  The webhook URL is read from a file outside version
  control. A missing file makes every notification a silent no-op, which is
  what you want on a developer machine and what stops a test run from posting
  into a live channel.
"""

from __future__ import annotations

import json
import logging
import os
import traceback as tb_module
import urllib.error
import urllib.request
from pathlib import Path
from typing import Mapping, Sequence

log = logging.getLogger(__name__)

WEBHOOK_ENV_VAR = "REDACTOR_TEAMS_WEBHOOK"
WEBHOOK_FILE = Path(__file__).resolve().parent / "teams_webhook.txt"
TIMEOUT_SEC = 10
TRACEBACK_TAIL_LINES = 20

COLOR_INFO = "2B7CD3"
COLOR_SUCCESS = "2E7D32"
COLOR_WARN = "ED8936"
COLOR_ERROR = "C53030"


def _webhook_url() -> str | None:
    """Environment variable first, then the local file. None disables posting."""
    from_env = os.environ.get(WEBHOOK_ENV_VAR, "").strip()
    if from_env:
        return from_env

    if not WEBHOOK_FILE.exists():
        return None

    for line in WEBHOOK_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        # Allow comments so whoever set it up can leave a note about which
        # channel this points at.
        if line and not line.startswith("#"):
            return line
    return None


def _card(*, title: str, summary: str, color: str, sections: Sequence[Mapping] = ()) -> dict:
    card: dict = {
        "@type": "MessageCard",
        "@context": "https://schema.org/extensions",
        "themeColor": color,
        "summary": summary,
        "title": title,
    }
    if sections:
        card["sections"] = list(sections)
    return card


def _post(card: Mapping) -> bool:
    url = _webhook_url()
    if not url:
        log.debug("No webhook configured, skipping notification")
        return False

    request = urllib.request.Request(
        url,
        data=json.dumps(dict(card)).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SEC) as response:
            if 200 <= response.status < 300:
                return True
            log.warning("Notification returned HTTP %s", response.status)
            return False
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            body = "(no body)"
        log.warning("Notification failed, HTTP %s: %s", e.code, body)
        return False
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        log.warning("Notification transport error: %s", e)
        return False


def notify_start(manifest_name: str, packet_name: str) -> None:
    _post(_card(
        title="Document pipeline: run started",
        summary="Run started",
        color=COLOR_INFO,
        sections=[{"text": f"Processing **{manifest_name}** and **{packet_name}**."}],
    ))


def notify_complete(
    date: str,
    *,
    matched: int,
    customer_ready: int,
    needs_review: int,
    not_found: int,
    report_link: str | None = None,
) -> None:
    body = (
        f"Processed **{matched}** shipments: **{customer_ready}** delivered, "
        f"**{needs_review}** held for review, **{not_found}** requested but not "
        f"in the packet."
    )
    link = (
        f"Report: [{Path(report_link).name}]({report_link})"
        if report_link
        else "_Report link unavailable._"
    )
    _post(_card(
        # Green only when nothing needs a human. Amber otherwise, because a
        # run that held packets is not finished work, it is a queue.
        title=f"Document pipeline: run complete ({date})",
        summary=f"{customer_ready} delivered, {needs_review} held",
        color=COLOR_SUCCESS if needs_review == 0 else COLOR_INFO,
        sections=[{"text": f"{body}\n\n{link}"}],
    ))


def notify_held(date: str, shipment_id: str, reason: str) -> None:
    """One card per held packet, so the queue is visible without opening a file."""
    _post(_card(
        title=f"Document pipeline: held for review ({date})",
        summary=f"Held: {shipment_id}",
        color=COLOR_WARN,
        sections=[{"text": f"Shipment **{shipment_id}** was held: _{reason}_"}],
    ))


def notify_unpaired(date: str, present: str, missing: str) -> None:
    _post(_card(
        title=f"Document pipeline: waiting on an input ({date})",
        summary=f"Unpaired input for {date}",
        color=COLOR_WARN,
        sections=[{
            "text": (
                f"Only half of the pair for **{date}** has arrived.\n\n"
                f"Present: {present}\n\nMissing: **{missing}**"
            )
        }],
    ))


def notify_error(date: str | None, reason: str, error: BaseException | str | None = None) -> None:
    """Post a failure, with the tail of the traceback.

    The tail rather than the whole thing: the useful frames are at the bottom,
    and a full trace turns a chat card into a scroll bar.
    """
    trace = ""
    if isinstance(error, BaseException):
        trace = "".join(tb_module.format_exception(type(error), error, error.__traceback__))
    elif isinstance(error, str):
        trace = error

    block = ""
    if trace:
        tail = "\n".join(trace.strip().splitlines()[-TRACEBACK_TAIL_LINES:])
        block = f"\n\n```\n{tail}\n```"

    _post(_card(
        title=f"Document pipeline: run failed ({date or 'unknown date'})",
        summary="Run failed",
        color=COLOR_ERROR,
        sections=[{"text": f"{reason}{block}"}],
    ))
