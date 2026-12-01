"""Write the provisioning files where Grafana loads them, when the station's settings say where.

The alert rules go through `grafana.files.sync`, which keeps a record of what it wrote so a
removed rule is deleted by its uid. The dashboard is one JSON file, replaced whole. Both are
written only to the directories the `provisioning` section names; with none named, nothing is
written and the station behaves as it did before.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import httpx2

from ecowitt.collector.admin import grafana, lookups
from ecowitt.collector.admin.stationconfig import ProvisioningEntry
from ecowitt.collector.grafana import files, render
from ecowitt.core.units import Units

logger = logging.getLogger(__name__)

#: The file names the dashboard and the record of the rule files take in their directories.
DASHBOARD_FILE = "weather.json"
RECORD_FILE = "provisioning-state.json"


@dataclass(frozen=True)
class Outcome:
    """What one publish did, why it could not, and why any deletion is still waiting."""

    alerts: files.Written | None = None
    dashboard: Path | None = None
    error: str | None = None
    waiting: str | None = None


async def confirm_gone(
    client: httpx2.AsyncClient, url: str, token: str, uids: Iterable[str]
) -> set[str]:
    """Which of `uids` Grafana no longer has: its rule API answers 404 for them.

    Any other answer, or a failure to ask, leaves the uid out, so its deletion file stays.
    """
    gone: set[str] = set()
    base = url.rstrip("/")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        health = await client.get(base + "/api/health", timeout=lookups.TIMEOUT_SECONDS)
    except httpx2.RequestError as exc:
        logger.info("cannot reach Grafana to confirm deletions: %s", type(exc).__name__)
        return gone
    if health.status_code != 200:
        # A 404 from an address that is not Grafana's rule API proves nothing about the rule.
        return gone
    for uid in uids:
        try:
            response = await client.get(
                base + f"/api/v1/provisioning/alert-rules/{uid}",
                headers=headers,
                timeout=lookups.TIMEOUT_SECONDS,
            )
        except httpx2.RequestError as exc:
            logger.info("cannot ask Grafana about rule %s: %s", uid, type(exc).__name__)
            continue
        if response.status_code == 404:
            gone.add(uid)
    return gone


def publish(
    entry: ProvisioningEntry, units: Units, state_dir: Path, confirmed_gone: set[str]
) -> Outcome:
    """Write the files the entry names, returning what was written or why it failed.

    `state_dir` holds the record of the rule files, outside the directory Grafana reads.
    `confirmed_gone` lists the uids Grafana has finished deleting, as `confirm_gone` reports.
    A failure writing one file is reported and does not stop the other.
    """
    alerts: files.Written | None = None
    dashboard: Path | None = None
    errors: list[str] = []
    if entry.alerts_dir and not entry.datasource:
        errors.append("alert rule files: set the data source uid first")
    elif entry.alerts_dir:
        try:
            directory = Path(entry.alerts_dir)
            files.atomic(directory / files.TEMPLATES_FILE, files.templates_yaml())
            files.atomic(
                directory / files.CONTACT_POINTS_FILE,
                files.contact_points_yaml(entry.webhook_url, entry.token_file),
            )
            document = grafana.provisioning(units, entry.datasource)
            alerts = files.sync(
                Path(entry.alerts_dir),
                files.rule_files(document, folder=entry.folder),
                state_dir / RECORD_FILE,
                confirmed_gone,
            )
        except (OSError, ValueError) as exc:
            errors.append(f"alert rule files: {exc}")
    if entry.dashboards_dir and not entry.datasource:
        errors.append("dashboard file: set the data source uid first")
    elif entry.dashboards_dir:
        try:
            dashboard = Path(entry.dashboards_dir) / DASHBOARD_FILE
            files.atomic(dashboard, render.dumps(_dashboard(units, entry.datasource)))
        except OSError as exc:
            errors.append(f"dashboard file: {exc}")
    if errors:
        logger.warning("provisioning files not all written: %s", "; ".join(errors))
    return Outcome(alerts, dashboard, "; ".join(errors) or None)


def _dashboard(units: Units, datasource: str) -> dict[str, object]:
    """The dashboard, reading `datasource` through its data source variable, as a push does."""
    dashboard = render.dashboard(units)
    dashboard["id"] = None
    for variable in dashboard["templating"]["list"]:
        if variable["type"] == "datasource":
            variable["current"] = {"text": datasource, "value": datasource}
    return dashboard
