"""Run both listeners in one process.

One process rather than two containers because the admin listener renders what the ingest
listener has just received, and one event loop rather than two threads because both are
asyncio servers already.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable, Iterable, Iterator

import httpx2
import uvicorn

from ecowitt.collector.admin import app as admin
from ecowitt.collector.admin import auth
from ecowitt.collector.admin.app import AdminContext
from ecowitt.collector.admin.calibration import CalibrationMonitor
from ecowitt.collector.admin.configstore import ConfigStore
from ecowitt.collector.admin.forecastfeed import ForecastFeed
from ecowitt.collector.admin.modelfeed import ModelFeed
from ecowitt.collector.admin.provisioningfeed import ProvisioningFeed
from ecowitt.collector.config import Settings, get_settings
from ecowitt.collector.delivery.database import ConfiguredStore
from ecowitt.collector.delivery.delivery import Delivery
from ecowitt.collector.delivery.heartbeat import Heartbeat
from ecowitt.collector.delivery.metadata import MetadataPublisher
from ecowitt.collector.delivery.recompute import WindRecompute
from ecowitt.collector.delivery.spool import Spool
from ecowitt.collector.ingest import app as ingest
from ecowitt.collector.ingest.app import ReportHandler
from ecowitt.collector.ingest.handler import StationHandler
from ecowitt.collector.ingest.pending import PendingStations
from ecowitt.collector.state import State
from ecowitt.core.store import settings as store_settings
from ecowitt.core.store.query import Reader

logger = logging.getLogger(__name__)


class _Listener(uvicorn.Server):
    """A uvicorn server that leaves the process's signal handlers alone."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        """Install nothing, so one handler can serve both listeners.

        `uvicorn.Server.serve` wraps itself in this, and the base implementation points
        SIGINT and SIGTERM at its own `handle_exit` with `signal.signal` -- which keeps a
        single handler per signal. With two servers in one process the second would displace
        the first, so a SIGTERM would stop only one of them and the process would hang in
        `asyncio.gather` until something sent SIGKILL. `run` installs one handler that stops
        every listener instead.
        """
        yield

    async def notify_serving(self, state: State, attribute: str) -> None:
        """Set `attribute` on `state` once this listener is accepting connections."""
        while not self.started:
            await asyncio.sleep(0.05)
        setattr(state, attribute, True)


#: Libraries that log every request at INFO. A station reports every few seconds, so at the
#: default level each would add a line per report, for ever; their warnings still get through.
CHATTY_LOGGERS = ("httpx2", "httpcore2")


def configure_logging(level: str) -> None:
    """Send the application's logs to stderr at the configured level."""
    logging.basicConfig(
        level=level.upper(),
        format="%(asctime)s %(levelname)-8s %(name)s  %(message)s",
    )
    # From the argument rather than read back from the root logger: basicConfig does nothing
    # when the root logger already has handlers, so the root level is not a reliable echo.
    configured = logging.getLevelNamesMapping()[level.upper()]
    for name in CHATTY_LOGGERS:
        logging.getLogger(name).setLevel(max(logging.WARNING, configured))


def stop_all(listeners: Iterable[_Listener]) -> None:
    """Ask every listener to finish serving."""
    logger.info("shutting down")
    for listener in listeners:
        listener.should_exit = True


#: Most a request's line and headers may take together. A console's request is a few hundred
#: bytes; the cap stops an anonymous caller making the process buffer megabytes of headers,
#: which happens before the application, its body cap or its rate limit sees the request.
MAX_HEADER_BYTES = 16 * 1024

#: Most connections each listener holds at once; beyond it, new requests get a 503. A station
#: holds one for a moment per report, so this bounds what slow or idle callers can pin open.
MAX_CONNECTIONS = 64


def _limits() -> dict[str, object]:
    """Connection and header bounds shared by both listeners.

    h11 rather than httptools, because only h11 has a limit on incomplete headers.
    """
    return {
        "http": "h11",
        "h11_max_incomplete_event_size": MAX_HEADER_BYTES,
        "limit_concurrency": MAX_CONNECTIONS,
    }


def build(
    settings: Settings,
    handler: ReportHandler,
    state: State,
    context: AdminContext | None = None,
) -> tuple[_Listener, _Listener]:
    """Build the two listeners. Without an admin context, the admin pages edit nothing."""
    ingest_listener = _Listener(
        uvicorn.Config(
            app=ingest.build_app(settings, state, handler),
            host=settings.ingest_host,
            port=settings.ingest_port,
            # No `server: uvicorn` header, so the port does not name its software.
            server_header=False,
            # No access log: this listener answers the open internet, and a request line
            # would copy the ingest path -- which may carry a secret segment -- into the log
            # on every report. The handler logs an accepted report itself.
            access_log=False,
            log_config=None,
            **_limits(),  # type: ignore[arg-type]
        )
    )
    admin_listener = _Listener(
        uvicorn.Config(
            app=admin.build_app(context or AdminContext(settings, state)),
            host=settings.admin_host,
            port=settings.admin_port,
            log_config=None,
            **_limits(),  # type: ignore[arg-type]
        )
    )
    return ingest_listener, admin_listener


def _use_store(writer: ConfiguredStore, config: ConfigStore) -> None:
    """Point the writer at the connection the configuration names, or at none."""
    entry = config.document.store
    writer.configure(entry.kind if entry else None, entry.connection if entry else {})


def warn_if_admin_unauthenticated(settings: Settings, login_set: bool = False) -> bool:
    """Say so when the admin listener has no login, returning whether it warned.

    The bind address cannot tell whether that matters. The shipped artefact is a container,
    where a loopback bind is unreachable even through a published port, so the admin listener
    always binds every interface; what keeps it private is where the host publishes it, which
    the process cannot see. Whether a login is set is the one thing it can see, so that is what
    the warning keys on.
    """
    if login_set:
        return False
    logger.warning(
        "the admin interface has no login: publish port %d on loopback only, behind a reverse "
        "proxy, or set a login on the setup page",
        settings.admin_port,
    )
    return True


async def run(settings: Settings | None = None, handler: ReportHandler | None = None) -> None:
    """Serve until a signal arrives.

    Without a handler given, reports are authenticated against the configuration file and
    delivered to InfluxDB, through the spool when it cannot take them. A configuration file
    that exists but cannot be read stops startup with the reason, rather than serving with no
    stations and discarding every report.
    """
    settings = settings or get_settings()
    state = State()
    background: list[asyncio.Task[None]] = []
    closers: list[Callable[[], Awaitable[None]]] = []
    context: AdminContext | None = None
    if handler is None:
        store = ConfigStore(settings.config_file)
        writer = ConfiguredStore()
        # The connection lives in the configuration file, so a save on the setup page swaps the
        # store with no restart; subscribing applies the saved one at once.
        store.subscribe(lambda _: _use_store(writer, store))
        lookup_client = httpx2.AsyncClient()
        closers += [writer.aclose, lookup_client.aclose]
        spool = Spool(settings.spool_dir, settings.spool_max_bytes)
        heartbeat = None
        if settings.heartbeat_url:
            heartbeat = Heartbeat(
                lookup_client,
                settings.heartbeat_url,
                interval_seconds=settings.heartbeat_interval_seconds,
                state=state,
            )
            logger.info("heartbeat to %s after each write", heartbeat.host)
        delivery = Delivery(
            writer, spool, state, on_written=heartbeat.written if heartbeat else lambda _: None
        )
        secret = auth.load_secret(settings.secret_file)
        pending, calibration = PendingStations(key=secret), CalibrationMonitor()
        model = ModelFeed(
            lambda: store.stations,
            delivery,
            calibration,
            lookup_client,
            url=settings.open_meteo_url,
            interval_seconds=settings.model_interval_seconds,
            state=state,
        )
        station_handler = StationHandler(
            store.stations,
            delivery,
            pending=pending,
            calibration=calibration,
            model_wind=model.wind,
        )
        store.subscribe(lambda stations: setattr(station_handler, "config", stations))
        # Subscribing delivers the current configuration at once, so every station's settings
        # are published at startup, then again only when a change alters them.
        metadata = MetadataPublisher(delivery, state=state)
        store.subscribe(metadata.update)
        handler = station_handler
        forecast = ForecastFeed(
            lambda: store.stations,
            delivery,
            lookup_client,
            url=settings.open_meteo_url,
            interval_seconds=settings.forecast_interval_seconds,
            state=state,
        )
        store.subscribe(lambda _: forecast.wake())
        provisioning = ProvisioningFeed(lambda: store.document, lookup_client, settings.data_dir)
        store.subscribe(lambda _: provisioning.wake())
        recompute = WindRecompute(delivery, lambda: _reader(store))
        closers.append(recompute.aclose)
        context = AdminContext(
            settings,
            state,
            secret=secret,
            store=store,
            handler=station_handler,
            pending=pending,
            calibration=calibration,
            spool=spool,
            database=writer,
            http=lookup_client,
            model=model,
            recompute=recompute,
            sink=delivery,
            make_reader=lambda: _reader(store),
            provisioning=provisioning,
        )
        store.subscribe(lambda _: model.wake())
        calibration.on_step = model.wake
        logger.info("stations: %s", ", ".join(store.stations.names) or "none configured")
        if not writer.configured:
            logger.warning("no database is configured: reports are spooled until one is set up")
        background += [
            asyncio.create_task(delivery.run(), name="spool-replay"),
            asyncio.create_task(model.run(), name="weather-model"),
            asyncio.create_task(forecast.run(), name="weather-forecast"),
            asyncio.create_task(metadata.run(), name="station-metadata"),
            asyncio.create_task(provisioning.run(), name="provisioning-files"),
        ]
        if heartbeat is not None:
            background.append(asyncio.create_task(heartbeat.run(), name="heartbeat"))
    ingest_listener, admin_listener = build(settings, handler, state, context)

    warn_if_admin_unauthenticated(
        settings, context is not None and context.document.admin is not None
    )

    listeners = (ingest_listener, admin_listener)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_all, listeners)

    logger.info(
        "ingest on %s:%d%s, admin on %s:%d",
        settings.ingest_host,
        settings.ingest_port,
        settings.ingest_path,
        settings.admin_host,
        settings.admin_port,
    )
    try:
        await asyncio.gather(
            ingest_listener.serve(),
            admin_listener.serve(),
            ingest_listener.notify_serving(state, "ingest_serving"),
            admin_listener.notify_serving(state, "admin_serving"),
        )
    finally:
        for task in background:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for close in closers:
            await close()


def _reader(store: ConfigStore) -> Reader | None:
    """A reader for the configured database, or None when there is none or it cannot be read."""
    entry = store.document.store
    if entry is None or not store_settings.KINDS[entry.kind].readable:
        return None
    return store_settings.reader_from(entry.kind, entry.connection)


def main() -> None:
    """Configure logging and serve."""
    settings = get_settings()
    configure_logging(settings.log_level)
    asyncio.run(run(settings))
