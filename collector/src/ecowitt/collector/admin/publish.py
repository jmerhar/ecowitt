"""Write the provisioning files where Grafana loads them, when the station's settings say where.

The alert rules go through `grafana.files.sync`, which keeps a record of what it wrote so a
removed rule is deleted by its uid. The dashboard is one JSON file, replaced whole. Both are
written only to the directories the `provisioning` section names; with none named, nothing is
written.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from ecowitt.collector.admin import grafana
from ecowitt.collector.admin.stationconfig import ProvisioningEntry
from ecowitt.collector.grafana import files, render
from ecowitt.core.units import Units

logger = logging.getLogger(__name__)

#: The file names the dashboard and the record of the rule files take in their directories.
DASHBOARD_FILE = "weather.json"
RECORD_FILE = "provisioning-state.json"


@dataclass(frozen=True)
class Outcome:
    """What one publish did, and why it could not."""

    alerts: files.Written | None = None
    dashboard: Path | None = None
    error: str | None = None


def publish(entry: ProvisioningEntry, units: Units, state_dir: Path) -> Outcome:
    """Write the files the entry names, returning what was written or why it failed.

    `state_dir` holds the record of the rule files, outside the directory Grafana reads. A
    failure writing one file is reported and does not stop the other.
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
                directory,
                files.rule_files(document, folder=entry.folder),
                state_dir / RECORD_FILE,
            )
        except (OSError, ValueError) as exc:
            errors.append(f"alert rule files: {exc}")
    if entry.dashboards_dir and not entry.datasource:
        errors.append("dashboard file: set the data source uid first")
    elif entry.dashboards_dir:
        try:
            dashboard = Path(entry.dashboards_dir) / DASHBOARD_FILE
            files.atomic(dashboard, render.dumps(files.dashboard_json(units, entry.datasource)))
        except OSError as exc:
            errors.append(f"dashboard file: {exc}")
    if errors:
        logger.warning("provisioning files not all written: %s", "; ".join(errors))
    return Outcome(alerts, dashboard, "; ".join(errors) or None)
