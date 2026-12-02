"""The provisioning files written where the station's settings name a directory."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from ecowitt.collector.admin import publish
from ecowitt.collector.admin.stationconfig import ProvisioningEntry
from ecowitt.collector.grafana import files
from ecowitt.core.units import Units


def test_nothing_is_written_when_no_directory_is_named(tmp_path: Path) -> None:
    outcome = publish.publish(ProvisioningEntry(), Units(), tmp_path)
    assert outcome == publish.Outcome(None, None, None)
    assert list(tmp_path.iterdir()) == []


def test_both_files_are_written_for_the_named_directories(tmp_path: Path) -> None:
    alerts, dashboards = tmp_path / "alerts", tmp_path / "dashboards"
    entry = ProvisioningEntry(
        datasource="test-uid", alerts_dir=str(alerts), dashboards_dir=str(dashboards)
    )

    outcome = publish.publish(entry, Units(), tmp_path / "state")

    assert outcome.error is None
    assert outcome.alerts is not None and outcome.alerts.rules
    assert all(
        yaml.safe_load((alerts / name).read_text())["groups"][0]["folder"] == "Weather"
        for name in outcome.alerts.rules
    )
    dashboard = json.loads((dashboards / publish.DASHBOARD_FILE).read_text())
    assert dashboard["uid"] == "ecowitt-weather"


def test_the_dashboard_reads_the_named_data_source(tmp_path: Path) -> None:
    entry = ProvisioningEntry(dashboards_dir=str(tmp_path), datasource="other-influx")
    publish.publish(entry, Units(), tmp_path / "state")
    dashboard = json.loads((tmp_path / publish.DASHBOARD_FILE).read_text())
    sources = [v for v in dashboard["templating"]["list"] if v["type"] == "datasource"]
    assert sources and all(v["current"]["value"] == "other-influx" for v in sources)


def test_a_failed_file_is_reported_and_the_other_still_written(tmp_path: Path) -> None:
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("a file, not a directory")
    entry = ProvisioningEntry(
        datasource="test-uid", alerts_dir=str(blocked), dashboards_dir=str(tmp_path / "ok")
    )

    outcome = publish.publish(entry, Units(), tmp_path / "state")

    assert outcome.error is not None and "alert rule files" in outcome.error
    assert outcome.dashboard == tmp_path / "ok" / publish.DASHBOARD_FILE
    assert outcome.dashboard.exists()


def test_the_notification_template_and_contact_points_are_written_with_the_rules(
    tmp_path: Path,
) -> None:
    alerts = tmp_path / "alerts"
    entry = ProvisioningEntry(
        datasource="u", alerts_dir=str(alerts), webhook_url="http://w/x", token_file="/t"
    )
    publish.publish(entry, Units(), tmp_path / "s")
    assert (alerts / files.TEMPLATES_FILE).read_text(encoding="utf-8") == files.templates_yaml()
    assert (alerts / files.CONTACT_POINTS_FILE).read_text(encoding="utf-8") == (
        files.contact_points_yaml("http://w/x", "/t")
    )


def test_a_missing_data_source_uid_is_reported_for_each_directory(tmp_path: Path) -> None:
    outcome = publish.publish(
        ProvisioningEntry(alerts_dir=str(tmp_path / "a"), dashboards_dir=str(tmp_path / "d")),
        Units(),
        tmp_path / "s",
    )
    assert "set the data source uid first" in (outcome.error or "")
    assert outcome.alerts is None and outcome.dashboard is None


def test_a_dashboard_that_cannot_be_written_is_reported(tmp_path: Path) -> None:
    blocked = tmp_path / "file"
    blocked.write_text("not a directory", encoding="utf-8")
    entry = ProvisioningEntry(datasource="u", dashboards_dir=str(blocked))
    outcome = publish.publish(entry, Units(), tmp_path / "s")
    assert outcome.error is not None and "dashboard file" in outcome.error
