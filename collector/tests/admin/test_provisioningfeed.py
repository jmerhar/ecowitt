"""The provisioning feed: writes what the configuration names, and confirms deletions."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx2

from ecowitt.collector.admin import provisioningfeed, publish
from ecowitt.collector.admin.stationconfig import (
    ConfigDocument,
    GrafanaEntry,
    ProvisioningEntry,
)
from ecowitt.collector.grafana import files
from ecowitt.core.testing import Received, StubInflux, serving


def feed(
    document: ConfigDocument, client: httpx2.AsyncClient, state: Path
) -> provisioningfeed.ProvisioningFeed:
    """A feed reading `document`, writing its state under `state`."""
    return provisioningfeed.ProvisioningFeed(lambda: document, client, state)


async def test_no_target_writes_nothing(tmp_path: Path) -> None:
    async with httpx2.AsyncClient() as client:
        f = feed(ConfigDocument(), client, tmp_path / "state")
        assert await f.refresh() == 0
    assert f.latest is None
    assert not (tmp_path / "state").exists()


async def test_a_configured_directory_is_written(tmp_path: Path) -> None:
    alerts = tmp_path / "alerts"
    document = ConfigDocument(
        provisioning=ProvisioningEntry(datasource="test-uid", alerts_dir=str(alerts))
    )
    async with httpx2.AsyncClient() as client:
        f = feed(document, client, tmp_path / "state")
        written = await f.refresh()
    assert written > 0
    assert (alerts / files.TEMPLATES_FILE).exists()
    assert f.latest is not None and f.latest.error is None


async def test_a_pending_deletion_is_removed_once_grafana_answers_404(tmp_path: Path) -> None:
    alerts = tmp_path / "alerts"
    state = tmp_path / "state"
    document = ConfigDocument(
        provisioning=ProvisioningEntry(datasource="test-uid", alerts_dir=str(alerts))
    )
    async with httpx2.AsyncClient() as client:
        f = feed(document, client, state)
        await f.refresh()
    # Simulate a rule that was removed: record it as pending deletion with its file gone.
    uid = "ecowitt-damp"
    (alerts / (uid + ".yaml")).unlink()
    files.atomic(alerts / files.deletion(uid)[0], files.deletion(uid)[1])
    record = files.State.load(state / publish.RECORD_FILE, alerts)
    record.deleting.append(uid)
    files.atomic(state / publish.RECORD_FILE, record.text())

    def respond(received: Received) -> tuple[int, str]:
        if received.path == "/api/health":
            return 200, "{}"
        return 404, "{}"

    async with serving(StubInflux("http://127.0.0.1", respond=respond)) as stub:
        document = ConfigDocument(
            provisioning=ProvisioningEntry(datasource="test-uid", alerts_dir=str(alerts)),
            grafana=GrafanaEntry(url=stub.url, token="glsa_test_token_0123456789"),
        )
        async with httpx2.AsyncClient() as client:
            await feed(document, client, state).refresh()
    assert not (alerts / files.deletion(uid)[0]).exists()


async def test_a_wake_runs_the_feed_again(tmp_path: Path) -> None:
    alerts = tmp_path / "alerts"
    runs: list[int] = []
    document = ConfigDocument(
        provisioning=ProvisioningEntry(datasource="test-uid", alerts_dir=str(alerts))
    )

    def counted() -> ConfigDocument:
        runs.append(1)
        return document

    async with httpx2.AsyncClient() as client:
        f = provisioningfeed.ProvisioningFeed(
            counted, client, tmp_path / "state", interval_seconds=3600
        )
        task = asyncio.create_task(f.run())
        try:
            async with asyncio.timeout(5):
                while not runs:
                    await asyncio.sleep(0.005)
                f.wake()
                while len(runs) < 2:
                    await asyncio.sleep(0.005)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert len(runs) >= 2


async def test_the_status_reports_what_the_last_run_wrote(tmp_path: Path) -> None:
    from ecowitt.collector.admin import app

    alerts = tmp_path / "alerts"
    document = ConfigDocument(
        provisioning=ProvisioningEntry(datasource="test-uid", alerts_dir=str(alerts))
    )
    async with httpx2.AsyncClient() as client:
        f = feed(document, client, tmp_path / "state")
        await f.refresh()
    context = app.AdminContext(settings=None, state=None, provisioning=f)  # type: ignore[arg-type]
    status = app._provisioning_status(context)
    assert status["enabled"] is True
    assert status["rules_written"] > 0 and status["error"] is None
    assert app._provisioning_status(app.AdminContext(settings=None, state=None)) == {
        "enabled": False
    }  # type: ignore[arg-type]


async def test_a_run_that_raises_is_reported_and_returns_zero(tmp_path: Path) -> None:
    def broken() -> ConfigDocument:
        raise RuntimeError("configuration unreadable")

    async with httpx2.AsyncClient() as client:
        f = provisioningfeed.ProvisioningFeed(broken, client, tmp_path / "state")
        assert await f.refresh() == 0
    assert f.latest is not None and "configuration unreadable" in (f.latest.error or "")


async def test_a_pending_deletion_without_a_connection_says_why_it_waits(tmp_path: Path) -> None:
    alerts = tmp_path / "alerts"
    document = ConfigDocument(
        provisioning=ProvisioningEntry(datasource="u", alerts_dir=str(alerts))
    )
    async with httpx2.AsyncClient() as client:
        f = feed(document, client, tmp_path / "state")
        await f.refresh()
        record = files.State.load(tmp_path / "state" / publish.RECORD_FILE, alerts)
        record.deleting.append("ecowitt-damp")
        files.atomic(tmp_path / "state" / publish.RECORD_FILE, record.text())
        await f.refresh()
    assert f.latest is not None
    assert "no Grafana connection saved" in (f.latest.waiting or "")

    from ecowitt.collector.admin import app

    status = app._provisioning_status(app.AdminContext(settings=None, state=None, provisioning=f))  # type: ignore[arg-type]
    assert "no Grafana connection saved" in status["deletions_waiting_because"]  # type: ignore[operator]
