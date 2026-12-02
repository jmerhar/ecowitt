"""The provisioning feed: writes what the configuration names, when it starts and when woken."""

from __future__ import annotations

import asyncio
from pathlib import Path

from ecowitt.collector.admin import provisioningfeed
from ecowitt.collector.admin.stationconfig import ConfigDocument, ProvisioningEntry


def feed(document: ConfigDocument, state: Path) -> provisioningfeed.ProvisioningFeed:
    """A feed reading `document`, writing its state under `state`."""
    return provisioningfeed.ProvisioningFeed(lambda: document, state)


async def test_no_target_writes_nothing(tmp_path: Path) -> None:
    f = feed(ConfigDocument(), tmp_path / "state")
    assert await f.refresh() == 0
    assert f.latest is None
    assert not (tmp_path / "state").exists()


async def test_a_configured_directory_is_written(tmp_path: Path) -> None:
    alerts = tmp_path / "alerts"
    document = ConfigDocument(
        provisioning=ProvisioningEntry(datasource="u", alerts_dir=str(alerts))
    )
    f = feed(document, tmp_path / "state")
    assert await f.refresh() > 0
    assert (alerts / "ecowitt-templates.yaml").exists()
    assert f.latest is not None and f.latest.error is None


async def test_a_wake_runs_the_feed_again(tmp_path: Path) -> None:
    alerts = tmp_path / "alerts"
    runs: list[int] = []
    document = ConfigDocument(
        provisioning=ProvisioningEntry(datasource="u", alerts_dir=str(alerts))
    )

    def counted() -> ConfigDocument:
        runs.append(1)
        return document

    f = provisioningfeed.ProvisioningFeed(counted, tmp_path / "state", interval_seconds=3600)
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

    document = ConfigDocument(
        provisioning=ProvisioningEntry(datasource="u", alerts_dir=str(tmp_path / "a"))
    )
    f = feed(document, tmp_path / "state")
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

    f = provisioningfeed.ProvisioningFeed(broken, tmp_path / "state")
    assert await f.refresh() == 0
    assert f.latest is not None and "configuration unreadable" in (f.latest.error or "")
