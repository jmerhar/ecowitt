"""The Grafana provisioning documents: the alert rules, read from the data source the station names.

Grafana loads these from files (see `grafana.files`), so the station never talks to Grafana's API.
"""

from __future__ import annotations

from typing import Any

from ecowitt.collector.grafana import render
from ecowitt.core.units import Units

#: The data source uid the rule files name, replaced by the configured one.
FILE_DATASOURCE = "weather"


def provisioning(units: Units, datasource: str = FILE_DATASOURCE) -> dict[str, Any]:
    """The alert rules as a provisioning document, reading `datasource`."""
    document = render.alerts(units)
    for group in document["groups"]:
        for rule in group["rules"]:
            _point_at(rule, datasource)
    return document


def _point_at(rule: dict[str, Any], datasource: str) -> None:
    """Make a rule's queries read `datasource` instead of the files' uid."""
    for step in rule["data"]:
        if step.get("datasourceUid") == FILE_DATASOURCE:
            step["datasourceUid"] = datasource
