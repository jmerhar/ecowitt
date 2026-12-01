"""Keep the provisioning files written where Grafana loads them: at startup, hourly, and on change.

The feed reads the configuration each time it runs, so a settings change takes effect when the
configuration is saved, through `wake`. A deletion that Grafana has not yet confirmed is asked
about on every run through the rule API, using the Grafana connection when there is one; without
a connection a pending deletion waits, which is what the record of it is kept for.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import httpx2
from jigkit.scheduler import Job, LoggingReporter, Schedule

from ecowitt.collector.admin import publish
from ecowitt.collector.admin.stationconfig import ConfigDocument
from ecowitt.collector.grafana import files

#: How often the files are checked against the configuration when nothing has changed.
INTERVAL_SECONDS = 3600

logger = logging.getLogger(__name__)


class ProvisioningFeed:
    """Writes the provisioning files the configuration names, and confirms deletions."""

    def __init__(
        self,
        document: Callable[[], ConfigDocument],
        client: httpx2.AsyncClient,
        state_dir: Path,
        *,
        interval_seconds: float = INTERVAL_SECONDS,
    ) -> None:
        self._document = document
        self._client = client
        self._state_dir = state_dir
        self._interval = interval_seconds
        self._wake = asyncio.Event()
        #: What the last run did, for the status page; None until it has run with a configuration.
        self.latest: publish.Outcome | None = None

    def wake(self) -> None:
        """Run now rather than when the interval is next up."""
        self._wake.set()

    async def refresh(self) -> int:
        """Publish once; returns how many files were written, and does nothing without a target."""
        try:
            document = self._document()
            entry = document.provisioning
            if entry is None or not (entry.alerts_dir or entry.dashboards_dir):
                self.latest = None
                return 0
            alerts = Path(entry.alerts_dir) if entry.alerts_dir else self._state_dir
            pending = files.pending(self._state_dir / publish.RECORD_FILE, alerts)
            connection = document.grafana
            gone: set[str] = set()
            if pending and connection is not None:
                gone = await publish.confirm_gone(
                    self._client, connection.url, connection.token, pending
                )
            outcome = publish.publish(entry, document.units, self._state_dir, gone)
            waiting = None
            if pending and connection is None:
                waiting = (
                    "no Grafana connection saved, so a removed rule waits for its confirmation"
                )
            elif pending:
                waiting = "Grafana has not yet reported the rule gone"
            self.latest = replace(outcome, waiting=waiting)
        except Exception as exc:  # noqa: BLE001 - a failed run is reported, and the next one tries
            logger.exception("provisioning files: the run failed")
            self.latest = publish.Outcome(error=f"{type(exc).__name__}: {exc}")
            return 0
        written = self.latest.alerts.rules if self.latest.alerts else ()
        return len(written) + (1 if self.latest.dashboard else 0)

    async def run(self) -> None:
        """Publish for ever, every interval or sooner when woken. Cancel the task to stop it."""
        job = Job("publish", self._interval, self.refresh, on_wake=True)
        await Schedule(LoggingReporter("provisioning files"), [job], wake=self._wake).run()
