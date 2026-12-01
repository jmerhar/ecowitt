"""The provisioning files written where the station's settings name a directory."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from ecowitt.collector.admin import publish
from ecowitt.collector.admin.stationconfig import ProvisioningEntry
from ecowitt.core.units import Units


def test_nothing_is_written_when_no_directory_is_named(tmp_path: Path) -> None:
    outcome = publish.publish(ProvisioningEntry(), Units(), tmp_path, set())
    assert outcome == publish.Outcome(None, None, None)
    assert list(tmp_path.iterdir()) == []


def test_both_files_are_written_for_the_named_directories(tmp_path: Path) -> None:
    alerts, dashboards = tmp_path / "alerts", tmp_path / "dashboards"
    entry = ProvisioningEntry(alerts_dir=str(alerts), dashboards_dir=str(dashboards))

    outcome = publish.publish(entry, Units(), tmp_path / "state", set())

    assert outcome.error is None
    assert outcome.alerts is not None and outcome.alerts.rules
    assert all(
        yaml.safe_load((alerts / name).read_text())["groups"][0]["folder"] == "Weather"
        for name in outcome.alerts.rules
    )
    dashboard = json.loads((dashboards / publish.DASHBOARD_FILE).read_text())
    assert dashboard["uid"] == "ecowitt-weather"
    assert dashboard["id"] is None


def test_the_dashboard_reads_the_named_data_source(tmp_path: Path) -> None:
    entry = ProvisioningEntry(dashboards_dir=str(tmp_path), datasource="other-influx")
    publish.publish(entry, Units(), tmp_path / "state", set())
    dashboard = json.loads((tmp_path / publish.DASHBOARD_FILE).read_text())
    sources = [v for v in dashboard["templating"]["list"] if v["type"] == "datasource"]
    assert sources and all(v["current"]["value"] == "other-influx" for v in sources)


def test_a_failed_file_is_reported_and_the_other_still_written(tmp_path: Path) -> None:
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("a file, not a directory")
    entry = ProvisioningEntry(alerts_dir=str(blocked), dashboards_dir=str(tmp_path / "ok"))

    outcome = publish.publish(entry, Units(), tmp_path / "state", set())

    assert outcome.error is not None and "alert rule files" in outcome.error
    assert outcome.dashboard == tmp_path / "ok" / publish.DASHBOARD_FILE
    assert outcome.dashboard.exists()


@pytest.mark.parametrize(
    ("status", "expected"),
    [(404, {"ecowitt-damp"}), (200, set())],
)
async def test_only_a_404_confirms_a_rule_is_gone(status: int, expected: set[str]) -> None:
    import httpx2

    from ecowitt.core.testing import Received, StubInflux, serving

    def respond(received: Received) -> tuple[int, str]:
        if received.path == "/api/health":
            return 200, "{}"
        assert received.path == "/api/v1/provisioning/alert-rules/ecowitt-damp"
        assert received.headers.get("authorization") == "Bearer tok"
        return status, "{}"

    async with (
        serving(StubInflux("http://127.0.0.1", respond=respond)) as stub,
        httpx2.AsyncClient() as client,
    ):
        gone = await publish.confirm_gone(client, stub.url, "tok", ["ecowitt-damp"])
    assert gone == expected


async def test_an_unreachable_grafana_confirms_nothing() -> None:
    import httpx2

    async with httpx2.AsyncClient() as client:
        gone = await publish.confirm_gone(client, "http://127.0.0.1:9", "tok", ["ecowitt-damp"])
    assert gone == set()


def test_the_notification_template_is_written_with_the_rules(tmp_path: Path) -> None:
    from ecowitt.collector.grafana import files

    alerts = tmp_path / "alerts"
    publish.publish(ProvisioningEntry(alerts_dir=str(alerts)), Units(), tmp_path / "s", set())
    assert (alerts / files.TEMPLATES_FILE).read_text(encoding="utf-8") == files.templates_yaml()


def test_the_contact_points_are_written_with_the_rules(tmp_path: Path) -> None:
    from ecowitt.collector.grafana import files

    alerts = tmp_path / "alerts"
    entry = ProvisioningEntry(alerts_dir=str(alerts), webhook_url="http://w/x", token_file="/t")
    publish.publish(entry, Units(), tmp_path / "s", set())
    assert (alerts / files.CONTACT_POINTS_FILE).read_text(encoding="utf-8") == (
        files.contact_points_yaml("http://w/x", "/t")
    )


async def test_a_404_from_something_that_is_not_grafana_confirms_nothing() -> None:
    import httpx2

    from ecowitt.core.testing import Received, StubInflux, serving

    def respond(received: Received) -> tuple[int, str]:
        return 404, "{}"

    async with (
        serving(StubInflux("http://127.0.0.1", respond=respond)) as stub,
        httpx2.AsyncClient() as client,
    ):
        gone = await publish.confirm_gone(client, stub.url, "tok", ["ecowitt-damp"])
    assert gone == set()


async def test_a_server_error_does_not_confirm_a_rule_gone() -> None:
    import httpx2

    from ecowitt.core.testing import Received, StubInflux, serving

    def respond(received: Received) -> tuple[int, str]:
        if received.path == "/api/health":
            return 200, "{}"
        return 500, "{}"

    async with (
        serving(StubInflux("http://127.0.0.1", respond=respond)) as stub,
        httpx2.AsyncClient() as client,
    ):
        gone = await publish.confirm_gone(client, stub.url, "tok", ["ecowitt-damp"])
    assert gone == set()
