"""The admin listener: status and setup pages, the read API, and health.

Reached through a reverse proxy or from the host, never from the open internet -- the
host-side publish binds it to loopback. Its routes are mounted only here, so the public
listener does not serve them under any configuration.

Every form is protected against cross-site submission (see `auth`), and the whole interface
except `/healthz` is behind the optional login once one is set.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx2
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jigkit.ratelimit import RateLimiter
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from ecowitt.collector.admin import auth, grafana, lookups, notifications, timezones
from ecowitt.collector.admin.calibration import CalibrationMonitor
from ecowitt.collector.admin.configstore import ConfigStore
from ecowitt.collector.admin.modelcompare import judge
from ecowitt.collector.admin.modelfeed import ModelFeed
from ecowitt.collector.admin.provisioningfeed import ProvisioningFeed
from ecowitt.collector.admin.stationconfig import (
    AdminLogin,
    ConfigDocument,
    GrafanaEntry,
    NotificationsEntry,
    ProvisioningEntry,
    Station,
    StationEntry,
    StoreEntry,
)
from ecowitt.collector.config import Settings
from ecowitt.collector.delivery.database import ConfiguredStore
from ecowitt.collector.delivery.recompute import WindRecompute
from ecowitt.collector.delivery.spool import Spool
from ecowitt.collector.grafana import files, render
from ecowitt.collector.http import BodyTooLarge, read_capped_body
from ecowitt.collector.ingest.handler import Sink, StationHandler
from ecowitt.collector.ingest.pending import PendingStations
from ecowitt.collector.state import State
from ecowitt.core import weathermodel, windheight
from ecowitt.core.store import settings as store_settings
from ecowitt.core.store.query import Reader, ReadError
from ecowitt.core.units import SYMBOLS, Kind, Units, from_canonical

logger = logging.getLogger(__name__)

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def duration(seconds: float | None) -> str:
    """An age or a length of time in the largest unit that reads well: 42 s, 5 min, 3 h 10 min."""
    if seconds is None:
        return "never"
    seconds = max(0, round(seconds))
    if seconds < 90:
        return f"{seconds} s"
    minutes = round(seconds / 60)
    if minutes < 90:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {rest} min" if rest else f"{hours} h"
    return f"{round(hours / 24)} days"


def ago(seconds: float | None) -> str:
    """When something last happened: "5 min ago", or "never"."""
    return "never" if seconds is None else f"{duration(seconds)} ago"


#: Where each radio band Ecowitt sells is for, from Ecowitt's own guide to choosing one.
BANDS = {
    "433": "for Australia, New Zealand and most other regions",
    "868": "for Europe and the UK",
    "915": "for North America",
    "920": "where local rules call for it",
}


def band(freq: str) -> str:
    """A console's radio band in words: "868M" is "868 MHz, for Europe and the UK"."""
    matched = re.fullmatch(r"(\d+)\s*M(?:Hz)?", freq.strip(), re.IGNORECASE)
    if matched is None:
        return freq
    megahertz = matched.group(1)
    region = BANDS.get(megahertz)
    return f"{megahertz} MHz, {region}" if region else f"{megahertz} MHz"


TEMPLATES.env.filters["duration"] = duration
TEMPLATES.env.filters["band"] = band
TEMPLATES.env.filters["ago"] = ago
#: Scripts the pages load. Served as files rather than inlined so they can be tested on their own.
STATIC_DIR = Path(__file__).parent / "static"
#: Largest form this listener will read.
MAX_FORM_BYTES = 64 * 1024
#: Shortest admin password accepted from the setup page.
MIN_PASSWORD_LENGTH = 8
#: Sensor identifiers as the field table produces them: `indoor`, `ch3`, `soil12`, `pm2`.
SENSOR_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")
#: Fields whose rows are worth showing on the status page, in display order.
SUMMARY_TABLES = ("indoor", "outdoor", "channel", "air", "probe")
#: The weather section's groups, and each field's label, in display order. Fields not listed
#: still show, under their own names, after these.
WEATHER_FIELDS: dict[str, dict[str, str]] = {
    "wind": {
        "speed": "Speed",
        "gust": "Gust",
        "max_daily_gust": "Strongest gust today",
        "speed_avg10m": "Speed, 10-minute average",
        "dir": "Direction",
        "dir_avg10m": "Direction, 10-minute average",
    },
    "rain": {
        "rate": "Rate",
        "raining": "Raining",
        "event": "This event",
        "hourly": "Past hour",
        "last24h": "Past 24 hours",
        "daily": "Today",
        "weekly": "This week",
        "monthly": "This month",
        "yearly": "This year",
        "total": "Total",
    },
    "solar": {"radiation": "Radiation", "illuminance": "Illuminance", "uv_index": "UV index"},
}
#: Fields a weather group leaves out. A rain gauge's running totals all follow from the rate and
#: today's total, which are enough to see that the gauge works.
WEATHER_HIDDEN: dict[str, frozenset[str]] = {
    "rain": frozenset({"event", "hourly", "last24h", "weekly", "monthly", "yearly", "total"}),
}
#: A station is overdue once its last report is older than this many upload intervals...
OVERDUE_INTERVALS = 3
#: ...or than this, whichever is longer.
OVERDUE_AT_LEAST_SECONDS = 300
#: Reports waiting in the spool longer than this mean the database has been away a while.
SPOOL_STALE_SECONDS = 300
#: The console's own report fields shown about it.
CONSOLE_FIELDS = ("model", "stationtype", "interval_s", "clock_skew_s", "freq")
#: Tables the status page shows in its own sections, so they are not repeated as other sensors.
SHOWN_ELSEWHERE = frozenset(
    {
        *SUMMARY_TABLES,
        *WEATHER_FIELDS,
        "derived",
        "ventilation",
        "battery",
        "station",
        "pressure",
        "unmapped",
    }
)
#: Unit suffixes as they appear in field names, with how each is written for people and how many
#: decimals it deserves. Matched as a whole suffix after an underscore, so `rate_mm_h` can only be
#: `mm_h`, never `mm`, and the order of this list does not matter.
UNITS: list[tuple[str, str, int]] = [
    ("mm_h", "mm/h", 1),
    ("hpa", "hPa", 1),
    ("inhg", "inHg", 2),
    ("mmhg", "mmHg", 1),
    ("in_h", "in/h", 2),
    ("kmh", "km/h", 1),
    ("mph", "mph", 1),
    ("ms", "m/s", 1),
    ("kn", "kn", 1),
    ("deg", "°", 0),
    ("mm", "mm", 1),
    ("in", "in", 2),
    ("wm2", "W/m²", 0),
    ("lux", "lx", 0),
    ("pct", "%", 0),
    ("ugm3", "µg/m³", 0),
    ("ppm", "ppm", 0),
    ("km", "km", 0),
    ("mi", "mi", 0),
    ("v", "V", 2),
    ("c", "°C", 1),
    ("f", "°F", 1),
    ("uscm", "µS/cm", 0),
    ("s", "s", 0),
    ("unix", "", 0),
]
COMPASS = (
    "N",
    "NNE",
    "NE",
    "ENE",
    "E",
    "ESE",
    "SE",
    "SSE",
    "S",
    "SSW",
    "SW",
    "WSW",
    "W",
    "WNW",
    "NW",
    "NNW",
)


@dataclass
class AdminContext:
    """Everything the admin pages read or change."""

    settings: Settings
    state: State
    secret: bytes = b""
    store: ConfigStore | None = None
    handler: StationHandler | None = None
    pending: PendingStations = field(default_factory=PendingStations)
    calibration: CalibrationMonitor = field(default_factory=CalibrationMonitor)
    spool: Spool | None = None
    #: The database writes go to; None for processes run without one.
    database: ConfiguredStore | None = None
    http: httpx2.AsyncClient | None = None
    #: The weather model feed, whose latest rows the status page compares with the readings.
    model: ModelFeed | None = None
    #: Recomputes a station's 10 m wind over its history, when the setup page asks.
    recompute: WindRecompute | None = None
    #: Station names to report when there is no store, for processes run without one.
    stations: list[str] = field(default_factory=list)
    #: Where rows the admin listener itself writes go -- the notifications Grafana sends.
    sink: Sink | None = None
    #: Writes the provisioning files the configuration names; None for processes without one.
    provisioning: ProvisioningFeed | None = None
    #: Whether a notification has been seen in the database; once true it stays true, so the
    #: notifications page need not ask again.
    notifications_seen: bool = False
    #: Where Grafana held the station's items the last time the Grafana page asked.
    last_provenance: grafana.Provenance | None = None
    #: A reader of the configured database, for the notifications page; None when it cannot be
    #: read back.
    make_reader: Callable[[], Reader | None] | None = None

    @property
    def document(self) -> ConfigDocument:
        """The configuration being edited, or an empty one when there is no store."""
        return self.store.document if self.store else ConfigDocument()

    @property
    def station_names(self) -> list[str]:
        return [s.name for s in self.document.stations] if self.store else list(self.stations)


def build_app(context: AdminContext) -> FastAPI:
    """Build the admin application."""
    app = FastAPI(
        title="Ecowitt Server",
        description="Status and configuration for Ecowitt Server.",
    )
    failed_logins = RateLimiter(rate=0.2, burst=10)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.middleware("http")
    async def require_login(request: Request, call_next: Any) -> Response:
        """Refuse unknown host names, and ask for the admin login once one is set.

        `/healthz` is exempt from both, so a health probe works under any name, and so is the
        notifications route, which Grafana posts to from wherever it runs and which checks its
        own token instead (`notifications`).

        Failed attempts spend from a small per-address budget, so the password cannot be
        guessed at speed even by someone who can reach the listener.
        """
        if request.url.path in ("/healthz", notifications.PATH):
            return await call_next(request)
        if not auth.host_allowed(
            request.headers.get("host", ""), context.settings.admin_host_names
        ):
            return PlainTextResponse(
                "This server does not answer for that host name; see ADMIN_HOSTS.",
                status_code=421,
            )
        login = context.document.admin
        if login is None:
            return await call_next(request)
        if auth.check_basic(
            request.headers.get("authorization"), login.username, login.password_hash
        ):
            return await call_next(request)
        client = request.client.host if request.client else "unknown"
        if not failed_logins.allow(client):
            return PlainTextResponse("Too many failed logins; wait a minute.", status_code=429)
        return PlainTextResponse(
            "Login required.",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Ecowitt Server", charset="UTF-8"'},
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, object]:
        """Report whether this process is serving.

        Both listeners are checked: one of the two failing to bind while the other serves
        would otherwise look healthy from here, with the station's reports going nowhere.
        """
        state = context.state
        serving = state.ingest_serving and state.admin_serving
        return {
            "status": "ok" if serving else "starting",
            "ingest_serving": state.ingest_serving,
            "admin_serving": state.admin_serving,
        }

    @app.get("/api/status")
    async def status() -> dict[str, object]:
        """What this process has received since it started.

        The shape of this response is the contract a separate frontend reads, so fields are
        added to it rather than renamed.
        """
        return _status(context)

    @app.get("/api/readings")
    async def readings() -> dict[str, object]:
        """Each station's latest report, as rows in the operator's units, with its warnings."""
        return {"stations": [_station_view(context, name) for name in context.station_names]}

    @app.get("/")
    async def status_page(request: Request) -> Response:
        """The status page, or the setup page on a fresh install with nothing configured."""
        document = context.document
        if context.store is not None and document.store is None and not document.stations:
            return RedirectResponse("/setup", status_code=303)
        return _render(
            request,
            context,
            "status.html",
            {
                "stations": [_station_view(context, name) for name in context.station_names],
                "status": _status(context),
                "spool_stale_seconds": SPOOL_STALE_SECONDS,
            },
        )

    @app.post("/setup/database")
    async def save_database(request: Request) -> Response:
        form = await _form(request, context)
        if isinstance(form, Response):
            return form
        return await _database_action(request, context, form)

    @app.get("/setup")
    async def setup_page(request: Request) -> Response:
        return _render(request, context, "setup.html", _setup_view(context))

    @app.post("/setup/units")
    async def save_units(request: Request) -> Response:
        form = await _form(request, context)
        if isinstance(form, Response):
            return form
        try:
            units = Units(
                **{
                    k: form.get(k, "")
                    for k in ("temperature", "pressure", "rain", "wind", "distance")
                }
            )
        except (ValueError, TypeError) as exc:
            return _setup_error(request, context, str(exc))
        return _save(
            request, context, context.document.model_copy(update={"units": units}), "Units saved."
        )

    @app.post("/setup/station")
    async def save_station(request: Request) -> Response:
        form = await _form(request, context)
        if isinstance(form, Response):
            return form
        return await _station_action(request, context, form)

    @app.post("/setup/recompute")
    async def recompute(request: Request) -> Response:
        form = await _form(request, context)
        if isinstance(form, Response):
            return form
        return _recompute_action(request, context, form)

    @app.post("/setup/admin")
    async def save_admin(request: Request) -> Response:
        form = await _form(request, context)
        if isinstance(form, Response):
            return form
        current = context.document.admin
        if form.get("enabled") != "on":
            if current is None:
                return RedirectResponse("/setup", status_code=303)
            return _save(
                request,
                context,
                context.document.model_copy(update={"admin": None}),
                "Login removed.",
            )
        username = form.get("username", "").strip()
        password = form.get("password", "")
        if not username:
            return _setup_error(request, context, "A login needs a username.")
        if current is not None and not password and not form.get("password_again"):
            renamed = current.model_copy(update={"username": username})
            return _save(
                request,
                context,
                context.document.model_copy(update={"admin": renamed}),
                "Login saved.",
            )
        if len(password) < MIN_PASSWORD_LENGTH:
            return _setup_error(
                request, context, f"Use a password of at least {MIN_PASSWORD_LENGTH} characters."
            )
        if password != form.get("password_again", ""):
            return _setup_error(request, context, "The two passwords differ.")
        login = AdminLogin(username=username, password_hash=auth.hash_password(password))
        # Saved last, so the response to this request is the last one served without the login.
        return _save(
            request, context, context.document.model_copy(update={"admin": login}), "Login set."
        )

    @app.post("/dismiss")
    async def dismiss(request: Request) -> Response:
        form = await _form(request, context)
        if isinstance(form, Response):
            return form
        entry = context.document.station(form.get("station", ""))
        if entry is None:
            return _setup_error(request, context, "No such station.")
        kind = form.get("kind", "")
        try:
            value = float(form.get("correction") or 0)
        except ValueError:
            value = 0.0
        updated = entry.model_copy(update={"dismissed": {**entry.dismissed, kind: value}})
        return _save(
            request,
            context,
            _with_station(context.document, entry.name, updated),
            "Warning dismissed.",
            page="/",
        )

    @app.post(notifications.PATH)
    async def record_notification(request: Request) -> Response:
        """Record a notification Grafana sent, posted by a webhook carrying the token."""
        entry = context.document.notifications
        client = request.client.host if request.client else "unknown"
        if not notifications.authorised(
            request.headers.get("authorization"), entry.token_hash if entry else None
        ):
            if not failed_logins.allow(client):
                return PlainTextResponse("Too many failed attempts; wait a minute.", 429)
            return PlainTextResponse("A valid token is required.", status_code=401)
        if context.sink is None:
            return PlainTextResponse("This process cannot write.", status_code=503)
        try:
            body = await read_capped_body(request, notifications.MAX_BYTES)
            found = notifications.row(json.loads(body), int(time.time()))
        except BodyTooLarge:
            return PlainTextResponse("Too large.", status_code=413)
        except ValueError as exc:
            return PlainTextResponse(f"Not a notification: {exc}", status_code=400)
        await context.sink.submit([found])
        return PlainTextResponse("Recorded.")

    @app.get("/notifications")
    async def notifications_page(request: Request) -> Response:
        """The notifications Grafana sent, newest first, filtered as the query string asks."""
        return _render(
            request,
            context,
            "notifications.html",
            await _notifications_view(context, dict(request.query_params)),
        )

    @app.get("/grafana")
    async def grafana_page(request: Request) -> Response:
        found = await _grafana_provenance(context)
        if found is not None:
            context.last_provenance = found
        return _render(request, context, "grafana.html", _grafana_view(context))

    @app.get("/grafana/{name}")
    async def grafana_file(name: str) -> Response:
        """One of the Grafana page's files, to download."""
        available = _grafana_files(context)
        if name not in available:
            return PlainTextResponse("No such file.", status_code=404)
        media_type, text = available[name]
        return Response(
            text,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    @app.post("/grafana/provisioning")
    async def save_provisioning(request: Request) -> Response:
        form = await _form(request, context)
        if isinstance(form, Response):
            return form
        return _save_provisioning(request, context, form)

    @app.post("/grafana/connection")
    async def save_grafana(request: Request) -> Response:
        form = await _form(request, context)
        if isinstance(form, Response):
            return form
        return await _grafana_connection_action(request, context, form)

    @app.post("/grafana/notifications")
    async def grafana_notifications(request: Request) -> Response:
        form = await _form(request, context)
        if isinstance(form, Response):
            return form
        return _notifications_action(request, context, form)

    @app.post("/grafana/push")
    async def push_grafana(request: Request) -> Response:
        form = await _form(request, context)
        if isinstance(form, Response):
            return form
        entry = context.document.grafana
        if entry is None:
            return _grafana_error(request, context, "Save a Grafana connection first.")
        parts = grafana.PARTS.get(form.get("what", "both"))
        if parts is None:
            return _grafana_error(request, context, "Choose what to push.")
        written = context.document.provisioning
        if written is not None and "rules" in parts and written.alerts_dir:
            return _grafana_error(
                request, context, "The alert rules are written to files on the station; push none."
            )
        if written is not None and "dashboard" in parts and written.dashboards_dir:
            return _grafana_error(
                request, context, "The dashboard is written to a file on the station; push none."
            )
        found = await _grafana_provenance(context)
        if found is not None:
            context.last_provenance = found
        try:
            done = await _with_client(
                context,
                lambda client: grafana.push(
                    client, entry.model_dump(), context.document.units, VERSION, parts
                ),
            )
        except grafana.GrafanaError as exc:
            return _grafana_error(request, context, f"Grafana refused: {exc}.")
        logger.info("pushed to Grafana: %s", done)
        return RedirectResponse(f"/grafana?{urlencode({'message': done})}", status_code=303)

    return app


#: The release running, from the installed package's metadata.
VERSION = package_version("ecowitt-collector")


def _status(context: AdminContext) -> dict[str, object]:
    """The `/api/status` document."""
    state, settings = context.state, context.settings
    return {
        "version": VERSION,
        "uptime_seconds": round(state.uptime_seconds, 1),
        "reports_accepted": state.reports_accepted,
        "reports_rejected": state.reports_rejected,
        "reports_rate_limited": state.reports_rate_limited,
        "seconds_since_last_report": _rounded(state.seconds_since_last_report),
        "ingest_path": settings.ingest_path,
        # Names only: a PASSKEY is a credential and the status API never returns one.
        "stations": context.station_names,
        "pending_stations": len(context.pending.list()),
        "writes": {
            "succeeded": state.writes_succeeded,
            "failed": state.writes_failed,
            "rejected": state.writes_rejected,
            "seconds_since_last_success": _rounded(state.seconds_since_last_write),
        },
        "spool": _spool_status(state, context.spool),
        "database": _database_status(context),
        "heartbeat": {
            "configured": state.heartbeat_configured,
            "seconds_since_last_ok": _rounded(state.seconds_since_last_heartbeat),
            "failures": state.heartbeat_failures,
        },
        "settings": {
            "published": state.settings_published,
            "seconds_since_last": _rounded(state.seconds_since_last_settings),
        },
        "model": {
            "seconds_since_last_ok": _rounded(state.seconds_since_last_model),
            "failures": state.model_failures,
        },
        "forecast": {
            "seconds_since_last_ok": _rounded(state.seconds_since_last_forecast),
            "failures": state.forecast_failures,
        },
        "recompute": _recompute_status(context),
        "grafana": _grafana_status(context),
        "provisioning": _provisioning_status(context),
    }


def _recompute_status(context: AdminContext) -> dict[str, object] | None:
    """The 10 m wind recompute's progress, or None before any has run."""
    if context.recompute is None or context.recompute.progress.state == "idle":
        return None
    p = context.recompute.progress
    return {
        "state": p.state,
        "station": p.station,
        "factor": round(p.factor, 4),
        "start": p.start.isoformat() if p.start else None,
        "end": p.end.isoformat() if p.end else None,
        "through": p.through.isoformat() if p.through else None,
        "rows": p.rows,
        "error": p.error,
    }


def _database_status(context: AdminContext) -> dict[str, object]:
    """The configured connection, with every secret reduced to whether it is set."""
    entry = context.document.store
    if entry is None:
        return {"kind": None, "configured": False}
    declared = store_settings.KINDS[entry.kind]
    values: dict[str, object] = {}
    for setting in declared.settings:
        value = entry.connection.get(setting.name, "")
        if setting.secret:
            values[f"{setting.name}_set"] = bool(value)
        elif setting.format == "url":
            values[setting.name] = _without_credentials(value)
        else:
            values[setting.name] = value or setting.default
    database = context.database
    return {
        "kind": entry.kind,
        "label": declared.label,
        "configured": True,
        "last_error": database.last_error if database else None,
        **values,
    }


def _provisioning_status(context: AdminContext) -> dict[str, object]:
    """What the provisioning feed last wrote: the rule files, the dashboard, and any error."""
    feed = context.provisioning
    latest = feed.latest if feed is not None else None
    if latest is None:
        return {"enabled": False}
    return {
        "enabled": True,
        "rules_written": len(latest.alerts.rules) if latest.alerts else 0,
        "deletions_pending": len(latest.alerts.deletions) if latest.alerts else 0,
        "deletions_waiting_because": latest.waiting,
        "rules_held": list(latest.alerts.held) if latest.alerts else [],
        "dashboard": str(latest.dashboard) if latest.dashboard else None,
        "error": latest.error,
    }


def _grafana_status(context: AdminContext) -> dict[str, object]:
    """The Grafana connection, with the token reduced to whether it is set."""
    entry = context.document.grafana
    if entry is None:
        return {"configured": False}
    return {
        "configured": True,
        "url": _without_credentials(entry.url),
        "token_set": bool(entry.token),
        "datasource": entry.datasource,
        "folder": entry.folder,
    }


def _grafana_files(context: AdminContext) -> dict[str, tuple[str, str]]:
    """The Grafana page's files, by download name: the media type and text of each, for the
    stored units and data source."""
    units = context.document.units
    entry = context.document.grafana
    provisioning_entry = context.document.provisioning or ProvisioningEntry()
    datasource = (
        provisioning_entry.datasource
        or (entry.datasource_uid if entry else None)
        or grafana.FILE_DATASOURCE
    )
    document = grafana.provisioning(units, datasource)
    return {
        "weather.json": ("application/json", render.dumps(render.dashboard(units))),
        "alerts.json": ("application/json", render.dumps(document)),
        "rule-group.json": (
            "application/json",
            render.dumps(grafana.rule_group(units, datasource)),
        ),
        "ecowitt-rules.yaml": (
            "application/yaml",
            files.rules_yaml(document, folder=provisioning_entry.folder),
        ),
        "ecowitt-contact-points.yaml": (
            "application/yaml",
            files.contact_points_yaml(
                provisioning_entry.webhook_url, provisioning_entry.token_file
            ),
        ),
        "ecowitt-templates.yaml": ("application/yaml", files.templates_yaml()),
    }


async def _grafana_provenance(context: AdminContext) -> grafana.Provenance | None:
    """Where Grafana holds the station's items, when a connection is saved and Grafana answers."""
    entry = context.document.grafana
    if entry is None:
        return None
    saved = {
        "url": entry.url,
        "token": entry.token,
        "datasource": entry.datasource,
        "folder": entry.folder,
    }
    try:
        if context.http is not None:
            return await grafana.provenance(context.http, saved)
        async with httpx2.AsyncClient() as client:
            return await grafana.provenance(client, saved)
    except grafana.GrafanaError:
        return None


def _grafana_view(
    context: AdminContext,
    *,
    message: str | None = None,
    error: str | None = None,
    draft: dict[str, str] | None = None,
    token: str | None = None,
    provenance: grafana.Provenance | None = None,
) -> dict[str, object]:
    """What the Grafana page shows: the files, the connection they are pushed through, and
    whether notifications are recorded -- with the token, just after it is made."""
    units = context.document.units
    files_ = _grafana_files(context)
    kinds = (Kind.TEMPERATURE, Kind.PRESSURE, Kind.RAIN, Kind.SPEED)
    feed = context.provisioning
    if provenance is None:
        provenance = context.last_provenance
    return {
        "units": ", ".join(SYMBOLS[from_canonical(k, 0.0, units)[1]] for k in kinds),
        "dashboard": files_["weather.json"][1],
        "provisioning": files_["alerts.json"][1],
        "files": [name for name in files_ if name not in ("alerts.json", "rule-group.json")],
        "group": grafana.rule_group(units)["title"],
        "provisioning_settings": context.document.provisioning or ProvisioningEntry(),
        "provisioning_status": _provisioning_status(context),
        "provenance": provenance,
        "refusal": {
            "rules": provenance is not None and provenance.rules is True,
            "dashboard": provenance is not None and provenance.dashboard is True,
        },
        "feed": feed is not None,
        "settings": grafana.SETTINGS,
        "connection": _grafana_status(context),
        "draft": draft,
        "message": message,
        "error": error,
        "recording": context.document.notifications is not None,
        "notifications_path": notifications.PATH,
        "token": token,
    }


#: The start of time for asking whether any notification has ever been recorded.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

#: The spans the notifications page offers, in days, and the one it opens with.
NOTIFICATION_DAYS = (1, 7, 30, 365)
DEFAULT_NOTIFICATION_DAYS = 7
#: The most notifications the page lists at once.
NOTIFICATION_LIMIT = 500


async def _notifications_view(context: AdminContext, query: dict[str, str]) -> dict[str, object]:
    """The notifications within the chosen span, newest first, and the choices to filter by."""
    days = int(query["days"]) if query.get("days", "").isdigit() else DEFAULT_NOTIFICATION_DAYS
    days = days if days in NOTIFICATION_DAYS else DEFAULT_NOTIFICATION_DAYS
    view: dict[str, object] = {
        "days": days,
        "spans": NOTIFICATION_DAYS,
        "rule": query.get("rule", ""),
        "status": query.get("status", ""),
        "recording": context.document.notifications is not None,
        "items": [],
        "rules": [],
        "more": False,
        "ever": False,
        "tab": _tab(query.get("tab", ""), False),
        "setup_files": [name for name in _grafana_files(context) if name.startswith("ecowitt-")],
    }
    reader = context.make_reader() if context.make_reader else None
    if reader is None:
        view["error"] = (
            "The database cannot be read back, so recorded notifications cannot be shown."
        )
        return view
    end = datetime.now(UTC)
    try:
        points = await reader.points(
            None,
            notifications.TABLE,
            ["title", "message", "rooms", "alerts"],
            start=end - timedelta(days=days),
            end=end,
        )
        if context.notifications_seen:
            view["ever"] = True
        else:
            view["ever"] = bool(
                await reader.points(None, notifications.TABLE, ["message"], start=_EPOCH, end=end)
            )
            context.notifications_seen = bool(view["ever"])
    except ReadError as exc:
        view["error"] = f"Could not read the notifications: {exc}"
        return view
    finally:
        await reader.aclose()
    view["tab"] = _tab(query.get("tab", ""), bool(view["ever"]))
    view["rules"] = sorted({p.tags.get("rule", "") for p in points} - {""})
    chosen = [
        p
        for p in reversed(points)
        if (not view["rule"] or p.tags.get("rule") == view["rule"])
        and (not view["status"] or p.tags.get("status") == view["status"])
    ]
    view["more"] = len(chosen) > NOTIFICATION_LIMIT
    view["items"] = [_notification(context, p) for p in chosen[:NOTIFICATION_LIMIT]]
    return view


def _tab(requested: str, ever: bool) -> str:
    """Which tab the notifications page shows: setup until a notification has arrived, unless the
    page asks for the other tab; setup can always be reached."""
    if requested in ("setup", "notifications"):
        return requested
    return "notifications" if ever else "setup"


def _notification(context: AdminContext, point: Any) -> dict[str, object]:
    """One notification as the page lists it, its time in its station's time zone: the one set,
    or the one its coordinates fall in."""
    station = point.tags.get("station", "")
    found = context.store.stations.get(station) if context.store and station else None
    zone = ZoneInfo(found.timezone) if found and found.timezone else UTC
    message = str(point.values.get("message", ""))
    return {
        "time": f"{point.time.astimezone(zone):%-d %b %Y %H:%M}",
        "zone": str(zone),
        "status": point.tags.get("status", ""),
        "rule": point.tags.get("rule", ""),
        "station": station,
        "receiver": point.tags.get("receiver", ""),
        "rooms": point.values.get("rooms", ""),
        "title": point.values.get("title", ""),
        "lines": [line for line in message.split(notifications.LINE_BREAK) if line],
    }


def _notifications_action(
    request: Request, context: AdminContext, form: dict[str, str]
) -> Response:
    """Make a new token for recording notifications, or stop recording them.

    A new token replaces the old one, and is shown once: only its hash is saved.
    """
    if context.store is None:
        return _grafana_error(request, context, "This process has no configuration file to change.")
    if form.get("action") == "stop":
        return _save(
            request,
            context,
            context.document.model_copy(update={"notifications": None}),
            "Stopped recording notifications.",
            page="/grafana",
        )
    token = notifications.new_token()
    entry = NotificationsEntry(token_hash=notifications.token_hash(token))
    try:
        context.store.replace(context.document.model_copy(update={"notifications": entry}))
    except OSError as exc:
        logger.exception("could not save the configuration")
        return _grafana_error(request, context, f"Could not save the configuration: {exc.strerror}")
    logger.info("configuration changed: made a new token for recording notifications")
    return _render(request, context, "grafana.html", _grafana_view(context, token=token))


#: The provisioning settings the Grafana page's form takes, by field name.
PROVISIONING_FIELDS = (
    "alerts_dir",
    "dashboards_dir",
    "folder",
    "datasource",
    "webhook_url",
    "token_file",
)


def _save_provisioning(request: Request, context: AdminContext, form: dict[str, str]) -> Response:
    """Save the provisioning settings; a form with every field blank turns the files off."""
    values = {name: form.get(name, "").strip() for name in PROVISIONING_FIELDS}
    defaults = ProvisioningEntry().model_dump()
    try:
        entry = ProvisioningEntry(
            alerts_dir=values["alerts_dir"] or None,
            dashboards_dir=values["dashboards_dir"] or None,
            **{name: values[name] or defaults[name] for name in PROVISIONING_FIELDS[2:]},
        )
    except ValidationError as exc:
        return _setup_error(request, context, _validation_message(exc))
    document = context.document.model_copy(update={"provisioning": entry})
    turned_off = not (entry.alerts_dir or entry.dashboards_dir)
    return _save(
        request,
        context,
        document,
        "Provisioning files turned off." if turned_off else "Provisioning settings saved.",
        page="/grafana",
    )


async def _grafana_connection_action(
    request: Request, context: AdminContext, form: dict[str, str]
) -> Response:
    """Save, test or remove the Grafana connection.

    A token left empty keeps the saved one, as the database token does; it is never put back
    into the page. Saving looks the data source up, so the rules offered for copying can name
    its uid, and so a name Grafana does not know is refused while it can still be corrected.
    """
    if form.get("action") == "clear":
        return _save(
            request,
            context,
            context.document.model_copy(update={"grafana": None}),
            "Grafana connection removed.",
            page="/grafana",
        )
    typed = {s.name: form.get(s.name, "").strip() for s in grafana.SETTINGS}
    saved = context.document.grafana
    values = grafana.values_of({**typed, "token": typed["token"] or (saved.token if saved else "")})
    found = store_settings.check(grafana.SETTINGS, values, "Grafana")
    if found:
        return _grafana_error(request, context, "; ".join(found) + ".", draft=typed)
    try:
        source = await _with_client(context, lambda client: grafana.check(client, values))
    except grafana.GrafanaError as exc:
        return _grafana_error(request, context, f"Grafana refused: {exc}.", draft=typed)
    if form.get("action") == "test":
        return _render(
            request,
            context,
            "grafana.html",
            _grafana_view(
                context,
                message=f"Grafana accepts the token, and {source.name} is an InfluxDB data "
                "source. Save to use it.",
                draft=typed,
            ),
        )
    entry = GrafanaEntry(**values, datasource_uid=source.uid)
    return _save(
        request,
        context,
        context.document.model_copy(update={"grafana": entry}),
        f"Saved the Grafana connection, reading the data source {source.name}.",
        page="/grafana",
    )


def _grafana_error(
    request: Request, context: AdminContext, error: str, *, draft: dict[str, str] | None = None
) -> Response:
    """The Grafana page again, with the error and whatever was typed into its form."""
    return _render(
        request,
        context,
        "grafana.html",
        _grafana_view(context, error=error, draft=draft),
        status_code=400,
    )


async def _with_client(context: AdminContext, call: Any) -> Any:
    """Run `call` with the shared HTTP client, or a short-lived one when there is none."""
    if context.http is not None:
        return await call(context.http)
    async with httpx2.AsyncClient() as client:
        return await call(client)


def _spool_status(state: State, spool: Spool | None) -> dict[str, object] | None:
    """What is waiting for InfluxDB, or None when this process keeps no spool."""
    if spool is None:
        return None
    stats = spool.stats()
    return {
        "waiting": stats.files,
        "bytes": stats.bytes,
        "oldest_seconds": _rounded(stats.oldest_seconds),
        "spooled_total": state.reports_spooled,
        "dropped": spool.dropped,
        "rejected_kept": spool.rejected_count(),
    }


def _station_view(context: AdminContext, name: str) -> dict[str, object]:
    """One station's latest readings, summarised per sensor, with its calibration warnings."""
    latest = context.handler.latest.get(name) if context.handler else None
    station = context.store.stations.get(name) if context.store else None
    warnings = context.calibration.warnings(station, int(time.time())) if station else []
    view: dict[str, object] = {
        "name": name,
        "timestamp": latest.timestamp if latest else None,
        "age_seconds": round((datetime.now(UTC) - latest.received_at).total_seconds(), 1)
        if latest
        else None,
        "sensors": _summarise(latest.points) if latest else [],
        "weather": [*_weather(latest.points), *_pressure_group(latest.points)] if latest else [],
        "others": _others(latest.points) if latest else [],
        "batteries": _loose_batteries(latest.points) if latest else [],
        "pressure": _pressure(latest.points) if latest else {},
        "warnings": [w.__dict__ for w in warnings],
        "console": _console(latest.points) if latest else {},
        "model": _model_view(context, station, latest.points if latest else []),
        "unmapped": sorted(k for p in latest.points if p.table == "unmapped" for k in p.fields)
        if latest
        else [],
        "rows": [
            {"table": p.table, "tags": dict(p.tags), "fields": p.fields} for p in latest.points
        ]
        if latest
        else [],
    }
    view["overdue"] = _overdue(view)
    return view


#: What the status page compares between a station and its weather model: the model's base field,
#: a label, and the station table (and sensor) holding the same field.
MODEL_COMPARED: list[tuple[str, str, str, str | None]] = [
    ("temp", "Temperature", "outdoor", "outdoor"),
    ("humidity", "Humidity", "outdoor", "outdoor"),
    ("dewpoint", "Dew point", "derived", "outdoor"),
    ("speed", "Wind speed", "wind_10m", None),
    ("gust", "Gust", "wind_10m", None),
    ("dir", "Wind direction", "wind", None),
    ("abs", "Absolute pressure", "pressure", None),
    ("radiation", "Radiation", "solar", None),
    ("uv_index", "UV index", "solar", None),
]
#: What only the model has, shown after the comparisons.
MODEL_ONLY = {"cloud_cover": "Cloud cover", "precip_15m": "Precipitation, past 15 min"}


def _model_view(
    context: AdminContext, station: Station | None, points: list[Any]
) -> dict[str, object] | None:
    """A station's latest model values beside its own readings, or None when it has no model.

    Both are stored under the same field names in the same units, so a model field is compared
    with the field of that name in the station's row for the same quantity.
    """
    row = context.model.latest.get(station.name) if context.model and station else None
    if row is None or station is None or station.model is None:
        return None
    items: list[dict[str, object]] = []
    if isinstance(code := row.fields.get("weather_code"), int):
        items.append(_model_item("Sky", weathermodel.describe(code)))
    by_base = {str(_item(key, value)["field"]): key for key, value in row.fields.items()}
    speed = row.fields.get(by_base.get("speed", ""))
    for base, label, table, sensor in MODEL_COMPARED:
        if base not in by_base:
            continue
        key = by_base[base]
        model_value = row.fields[key]
        own = next(
            (
                point.fields[key]
                for point in points
                if point.table == table
                and (sensor is None or dict(point.tags).get("sensor") == sensor)
                and key in point.fields
            ),
            None,
        )
        item = _model_item(label, str(_item(key, model_value)["text"]))
        if isinstance(own, float) and isinstance(model_value, float):
            difference = _wrapped(key, own - model_value)
            verdict = judge(
                base,
                own,
                model_value,
                difference,
                speed if isinstance(speed, float) else None,
                station.preferences.units,
            )
            item |= {
                "difference": _difference(key, difference),
                "ok": verdict.ok,
                "note": verdict.note,
            }
        items.append(item)
    for base, label in MODEL_ONLY.items():
        if base in by_base:
            items.append(
                _model_item(label, str(_item(by_base[base], row.fields[by_base[base]])["text"]))
            )
    return {
        "model": station.model,
        "label": weathermodel.MODELS.get(station.model, station.model),
        "age_seconds": max(0, round(time.time() - row.timestamp)),
        "items": items,
        "off": [item["label"] for item in items if item["ok"] is False],
    }


def _model_item(label: str, text: str) -> dict[str, object]:
    """A row of the model table with nothing to compare: no difference, and no verdict."""
    return {"label": label, "text": text, "difference": None, "ok": None, "note": None}


def _wrapped(key: str, difference: float) -> float:
    """A difference as it is shown and judged: rounded as its unit is displayed, so "+3.0 °C" is
    never called more than 3 °C off; directions take the short way round, within ±180°."""
    if key.endswith("_deg"):
        difference = (difference + 180) % 360 - 180
    digits = next((d for suffix, _, d in UNITS if key.endswith("_" + suffix)), 1)
    return round(difference, digits)


def _difference(key: str, difference: float) -> str:
    """A station-minus-model difference in the field's unit, signed."""
    for suffix, label, digits in UNITS:
        if key.endswith("_" + suffix):
            gap = "" if label in ("°", "%") else " "
            return f"{difference:+.{digits}f}{gap}{label}".rstrip()
    return f"{difference:+.1f}"


def _console(points: list[Any]) -> dict[str, object]:
    """What the console says about itself: model, firmware, upload interval, clock offset."""
    for point in points:
        if point.table == "station":
            return {k: point.fields[k] for k in CONSOLE_FIELDS if k in point.fields}
    return {}


def _overdue(view: dict[str, object]) -> bool:
    """Whether a station's last report is older than a few of its upload intervals."""
    age = view["age_seconds"]
    if not isinstance(age, int | float):
        return False
    console = view["console"]
    interval = console.get("interval_s") if isinstance(console, dict) else None
    grace = max(OVERDUE_INTERVALS * float(interval or 0), OVERDUE_AT_LEAST_SECONDS)
    return age > grace


def _summarise(points: list[Any]) -> list[dict[str, object]]:
    """Per-sensor climate, staleness and battery, in the order a person reads a house."""
    sensors: dict[str, dict[str, object]] = {}
    for point in points:
        tags = dict(point.tags)
        sensor = tags.get("sensor")
        if sensor is None:
            continue
        entry = sensors.setdefault(sensor, {"sensor": sensor, "name": tags.get("name", sensor)})
        if point.table in SUMMARY_TABLES:
            entry["temp"] = _field(point.fields, "temp_")
            entry["humidity"] = _field(point.fields, "humidity_")
            entry["table"] = point.table
        elif point.table == "derived":
            entry["dewpoint"] = _field(point.fields, "dewpoint_")
            entry["unchanged"] = point.fields.get("unchanged_s")
        elif point.table == "battery":
            entry["battery_low"] = point.fields.get("low")
    shown = [s for s in sensors.values() if "temp" in s]
    order = {table: i for i, table in enumerate(SUMMARY_TABLES)}
    return sorted(
        shown, key=lambda s: (order.get(str(s.get("table")), 99), _natural(str(s["sensor"])))
    )


#: The pressure fields the status page shows, matched whole: `rel_error_hpa` must not be read as
#: `rel`, nor `sea_temp_source` as `sea`.
PRESSURE_FIELD = re.compile(r"(abs|rel|sea|rel_error)_(hpa|inhg|mmhg)")


def _weather(points: list[Any]) -> list[dict[str, object]]:
    """Wind, rain and solar readings as labelled values, one group per row.

    Rain gets a group per gauge, since a station may have both a tipping bucket and a piezo.
    """
    groups = []
    for table, labels in WEATHER_FIELDS.items():
        for point in points:
            if point.table != table:
                continue
            gauge = dict(point.tags).get("gauge")
            title = table.capitalize() + (" (piezo)" if gauge == "piezo" else "")
            hidden = WEATHER_HIDDEN.get(table, frozenset())
            items = sorted(
                (
                    item
                    for item in (_item(key, value) for key, value in point.fields.items())
                    if item["field"] not in hidden
                ),
                key=lambda item: _order(labels, str(item["field"])),
            )
            for item in items:
                item["label"] = labels.get(str(item["field"]), str(item["field"]).replace("_", " "))
            groups.append({"title": title, "items": items})
    return groups


def _others(points: list[Any]) -> list[dict[str, object]]:
    """Rows from sensor families without a section of their own: soil, particulates, leaks."""
    rows = []
    for point in points:
        if point.table in SHOWN_ELSEWHERE:
            continue
        tags = dict(point.tags)
        items = [_item(key, value) for key, value in point.fields.items()]
        for item in items:
            item["label"] = str(item["field"]).replace("_", " ")
        family = point.table.replace("_", " ").capitalize()
        who = tags.get("name", tags.get("channel", ""))
        rows.append({"title": f"{family} · {who}" if who else family, "items": items})
    return rows


def _loose_batteries(points: list[Any]) -> list[dict[str, object]]:
    """Batteries of sensors with no row in the climate table, such as a rain gauge on its own."""
    shown = {s["sensor"] for s in _summarise(points)}
    batteries = []
    for point in points:
        tags = dict(point.tags)
        if point.table != "battery" or tags.get("sensor") in shown:
            continue
        fields = point.fields
        if "low" in fields:
            state, low = ("low" if fields["low"] else "ok"), bool(fields["low"])
        elif "voltage_v" in fields:
            state, low = f"{fields['voltage_v']:.2f} V", False
        elif "capacitor_v" in fields:
            state, low = f"{fields['capacitor_v']:.2f} V", False
        else:
            level = fields.get("level", 0)
            state, low = f"{level:.0f}/5", level <= 1
        batteries.append(
            {"name": tags.get("name", tags.get("sensor", "")), "state": state, "low": low}
        )
    return batteries


def _item(key: str, value: Any) -> dict[str, object]:
    """One field as display text: rounded for its unit, with the unit spelled for people."""
    if isinstance(value, bool):
        return {"field": key, "text": "yes" if value else "no"}
    if isinstance(value, str):
        return {"field": key, "text": value}
    for suffix, label, digits in UNITS:
        if key.endswith("_" + suffix):
            base = key[: -len(suffix) - 1]
            text = f"{value:.{digits}f}{'' if label in ('°', '%') else ' '}{label}".rstrip()
            if suffix == "deg":
                text += f" {COMPASS[round(value / 22.5) % 16]}"
            return {"field": base, "text": text}
    return {"field": key, "text": f"{value:g}"}


def _order(labels: dict[str, str], field: str) -> tuple[int, str]:
    """Labelled fields in their listed order, then the rest alphabetically."""
    keys = list(labels)
    return (keys.index(field), "") if field in keys else (len(keys), field)


def _pressure(points: list[Any]) -> dict[str, object]:
    """The pressure row's values, keyed without their unit suffix, with the unit alongside."""
    for point in points:
        if point.table != "pressure":
            continue
        out: dict[str, object] = {}
        for key, value in point.fields.items():
            matched = PRESSURE_FIELD.fullmatch(key)
            if matched:
                out[matched.group(1)] = value
                out["unit"] = matched.group(2)
        return out
    return {}


def _pressure_group(points: list[Any]) -> list[dict[str, object]]:
    """The pressure row as a weather group, absolute first; empty without a barometer."""
    pressure = _pressure(points)
    unit = pressure.get("unit")
    items = [
        {"field": key, "label": label, "text": _item(f"{key}_{unit}", pressure[key])["text"]}
        for key, label in (("abs", "Absolute"), ("rel", "Relative"), ("sea", "Sea level"))
        if key in pressure
    ]
    return [{"title": "Pressure", "items": items}] if items else []


def _field(fields: dict[str, Any], prefix: str) -> dict[str, object] | None:
    """The value and unit of the first field starting with `prefix` -- `temp_` finds `temp_c`."""
    for key, value in fields.items():
        if key.startswith(prefix):
            return {"value": value, "unit": key[len(prefix) :]}
    return None


def _natural(sensor: str) -> tuple[object, ...]:
    """Sort key putting `ch2` before `ch10`."""
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", sensor))


def _setup_view(
    context: AdminContext,
    *,
    error: str | None = None,
    message: str | None = None,
    draft: dict[str, object] | None = None,
    db_draft: dict[str, object] | None = None,
) -> dict[str, object]:
    """Everything the setup page shows."""
    document = context.document
    stations = []
    for entry in document.stations:
        latest = context.handler.latest.get(entry.name) if context.handler else None
        seen = [str(s["sensor"]) for s in _summarise(latest.points)] if latest else []
        sensor_ids = sorted(set(seen) | set(entry.sensors), key=_natural)
        derived = timezones.zone_at(entry.latitude, entry.longitude)
        wind_factor = windheight.factor(entry.anemometer_height_m, entry.wind_surroundings)
        stations.append(
            {
                "entry": entry,
                "sensor_ids": sensor_ids,
                "derived_zone": derived,
                "wind_factor": wind_factor,
            }
        )
    return {
        "document": document,
        "stations": stations,
        "pending": context.pending.list(),
        "editable": context.store is not None,
        "error": error,
        "message": message,
        "draft": draft,
        "units": Units(),
        "zones": timezones.all_zones(),
        "models": weathermodel.MODELS,
        "surroundings": windheight.SURROUNDINGS,
        "recompute": _recompute_status(context),
        "recomputable": _recomputable(context),
        "height_range": (windheight.MIN_HEIGHT_M, windheight.MAX_HEIGHT_M),
        "model_off": weathermodel.OFF,
        "kinds": list(store_settings.KINDS.values()),
        "database": _database_status(context),
        "db_draft": db_draft,
    }


async def _database_action(
    request: Request, context: AdminContext, form: dict[str, str]
) -> Response:
    """Save, test or remove the database connection.

    A secret left empty keeps the saved one when the kind is unchanged, so editing the URL does
    not mean typing the token again; secrets are never put back into the page.
    """
    action = form.get("action", "save")
    if action == "clear":
        return _save(
            request,
            context,
            context.document.model_copy(update={"store": None}),
            "Database connection removed; reports are spooled until one is set up.",
        )
    kind = form.get("kind", "")
    declared = store_settings.KINDS.get(kind)
    if declared is None:
        return _setup_error(request, context, "Choose a kind of database.")
    saved = context.document.store
    # Each kind's fields are prefixed with its name, since the form carries every kind's.
    typed = {s.name: form.get(f"{kind}.{s.name}", "").strip() for s in declared.settings}
    # What the page shows again after a test or a refusal: exactly what was typed, a secret
    # included -- it came from this browser in this request -- so nothing has to be re-entered.
    draft = {"kind": kind, "values": typed}
    values = {}
    for setting in declared.settings:
        value = typed[setting.name]
        if not value and setting.secret and saved is not None and saved.kind == kind:
            value = saved.connection.get(setting.name, "")
        if value:
            values[setting.name] = value
    found = store_settings.problems(kind, values)
    if found:
        return _setup_error(request, context, "; ".join(found) + ".", db_draft=draft)
    if action == "test":
        store = store_settings.store_from(kind, values)
        try:
            problem = await store.check()
        finally:
            await store.aclose()
        if problem:
            return _setup_error(
                request, context, f"{declared.label} refused: {problem}.", db_draft=draft
            )
        return _render(
            request,
            context,
            "setup.html",
            _setup_view(
                context,
                message=f"{declared.label} would accept writes. Save to use it.",
                db_draft=draft,
            ),
        )
    return _save(
        request,
        context,
        context.document.model_copy(update={"store": StoreEntry(kind=kind, **values)}),
        f"Saved the {declared.label} connection.",
    )


async def _station_action(
    request: Request, context: AdminContext, form: dict[str, str]
) -> Response:
    """Save, look up the elevation for, or delete one station."""
    document = context.document
    original = form.get("original", "")
    existing = document.station(original) if original else None
    action = form.get("action", "save")

    if action == "delete":
        if existing is None:
            return _setup_error(request, context, "No such station.")
        remaining = [s for s in document.stations if s.name != original]
        return _save(
            request,
            context,
            document.model_copy(update={"stations": remaining}),
            f"Removed {original}.",
        )

    passkey = existing.passkey if existing else form.get("passkey", "").strip()
    # Looked up, not removed: it leaves the list only once the station has been saved, so a
    # refused form or a lookup leaves it there to adopt again.
    adopted = context.pending.get(form["adopt"]) if not existing and form.get("adopt") else None
    if not existing and form.get("adopt"):
        if adopted is None:
            return _setup_error(request, context, "That station has not reported in the last hour.")
        passkey = adopted.passkey

    try:
        latitude = _optional_float(form.get("latitude"))
        longitude = _optional_float(form.get("longitude"))
        altitude = _optional_float(form.get("altitude_m"))
        # A form without the wind fields -- adopting a station, adding one by PASSKEY -- keeps
        # what is set.
        height = (
            _optional_float(form.get("anemometer_height_m"))
            if "anemometer_height_m" in form
            else (existing.anemometer_height_m if existing else None)
        )
    except ValueError:
        return _setup_error(
            request, context, "Coordinates, altitude and the anemometer's height must be numbers."
        )

    if action == "lookup":
        draft = dict(form)
        if latitude is None or longitude is None:
            return _setup_error(
                request, context, "Enter both coordinates to look up the altitude.", draft=draft
            )
        found = await _elevation(context, latitude, longitude)
        if found is None:
            return _setup_error(
                request,
                context,
                "The elevation services did not answer; enter the altitude by hand.",
                draft=draft,
            )
        draft["altitude_m"] = f"{found.metres:.0f}"
        return _render(
            request,
            context,
            "setup.html",
            _setup_view(
                context,
                message=f"{found.source} gives {found.metres:.0f} m for that point. Check it, "
                "add the height of the floor the console is on, and save.",
                draft=draft,
            ),
        )

    sensors: dict[str, str] = {}
    for key, value in form.items():
        if key.startswith("sensor_") and value.strip():
            sensors[key[len("sensor_") :]] = value.strip()
    new_id, new_name = (
        form.get("new_sensor_id", "").strip(),
        form.get("new_sensor_name", "").strip(),
    )
    if new_id or new_name:
        if not SENSOR_ID.fullmatch(new_id) or not new_name:
            return _setup_error(
                request, context, "A sensor needs an identifier like ch3 or indoor, and a name."
            )
        sensors[new_id] = new_name
    if any(not SENSOR_ID.fullmatch(k) for k in sensors):
        return _setup_error(request, context, "Sensor identifiers look like ch3 or indoor.")

    try:
        entry = StationEntry(
            name=form.get("name", "").strip(),
            passkey=passkey,
            altitude_m=altitude,
            latitude=latitude,
            longitude=longitude,
            timezone=form.get("timezone", "").strip() or None,
            weather_model=form.get("weather_model")
            or (existing.weather_model if existing else weathermodel.DEFAULT_MODEL),
            # Unticked, a checkbox is not sent: the model's choice beside it tells that apart from
            # a form without the box.
            weather_forecast="weather_forecast" in form
            if "weather_model" in form
            else (existing.weather_forecast if existing else False),
            anemometer_height_m=height,
            wind_surroundings=form.get("wind_surroundings")
            or (existing.wind_surroundings if existing else windheight.NONE),
            # A checkbox is sent only when ticked, so the wind section's presence tells an unticked
            # box from a form without it.
            wind_model_fallback="wind_model_fallback" in form
            if "anemometer_height_m" in form
            else (existing.wind_model_fallback if existing else True),
            sensors=sensors,
            dismissed=existing.dismissed if existing else {},
        )
    except ValidationError as exc:
        return _setup_error(request, context, _validation_message(exc))

    if existing:
        updated = _with_station(document, original, entry)
    else:
        updated = document.model_copy(update={"stations": [*document.stations, entry]})
    response = _save(request, context, updated, f"Saved {entry.name}.")
    if adopted is not None and response.status_code == 303:
        context.pending.discard(adopted.passkey)
    return response


def _recomputable(context: AdminContext) -> str | None:
    """Why history cannot be recomputed now, or None when it can."""
    entry = context.document.store
    if context.recompute is None or entry is None:
        return "Set up the database first."
    if not store_settings.KINDS[entry.kind].readable:
        return f"{store_settings.KINDS[entry.kind].label} cannot be read back yet."
    if context.recompute.running:
        return "A recompute is running; the status page shows its progress."
    return None


def _recompute_action(request: Request, context: AdminContext, form: dict[str, str]) -> Response:
    """Start recomputing a station's 10 m wind from the moment given, in its own time zone."""
    station = context.store.stations.get(form.get("station", "")) if context.store else None
    if station is None or context.recompute is None:
        return _setup_error(request, context, "No such station.")
    since = None
    text = form.get("since", "").strip()
    if text:
        try:
            local = datetime.fromisoformat(text)
        except ValueError:
            return _setup_error(request, context, "Give the start as a date and a time.")
        zone = ZoneInfo(station.timezone) if station.timezone else UTC
        since = local.replace(tzinfo=zone).astimezone(UTC)
    refused = context.recompute.start(station, since)
    if refused:
        return _setup_error(request, context, refused)
    message = (
        f"Recomputing the 10 m wind of {station.name} with ×{station.preferences.wind_factor:.2f}"
        f"{' from ' + text.replace('T', ' ') if text else ''}; the status page shows its progress."
    )
    return RedirectResponse(f"/setup?{urlencode({'message': message})}", status_code=303)


async def _elevation(
    context: AdminContext, latitude: float, longitude: float
) -> lookups.Elevation | None:
    """Look up an elevation with the shared client, or a short-lived one when there is none."""
    urls = {
        "opentopodata_url": context.settings.opentopodata_url,
        "open_elevation_url": context.settings.open_elevation_url,
    }
    if context.http is not None:
        return await lookups.elevation(context.http, latitude, longitude, **urls)
    async with httpx2.AsyncClient() as client:
        return await lookups.elevation(client, latitude, longitude, **urls)


def _with_station(document: ConfigDocument, name: str, entry: StationEntry) -> ConfigDocument:
    """The document with one station replaced."""
    return document.model_copy(
        update={"stations": [entry if s.name == name else s for s in document.stations]}
    )


def _save(
    request: Request,
    context: AdminContext,
    document: ConfigDocument,
    message: str,
    *,
    page: str = "/setup",
) -> Response:
    """Save a changed document and redirect, or show why it could not be saved."""
    if context.store is None:
        return _setup_error(request, context, "This process has no configuration file to change.")
    try:
        context.store.replace(document)
    except (ValidationError, ValueError) as exc:
        message_text = _validation_message(exc) if isinstance(exc, ValidationError) else str(exc)
        return _setup_error(request, context, message_text)
    except OSError as exc:
        logger.exception("could not save the configuration")
        return _setup_error(request, context, f"Could not save the configuration: {exc.strerror}")
    logger.info("configuration changed: %s", message)
    return RedirectResponse(f"{page}?{urlencode({'message': message})}", status_code=303)


def _setup_error(
    request: Request,
    context: AdminContext,
    error: str,
    *,
    draft: dict[str, object] | None = None,
    db_draft: dict[str, object] | None = None,
) -> Response:
    """The setup page again, with the error and whatever was typed into the refused form."""
    return _render(
        request,
        context,
        "setup.html",
        _setup_view(context, error=error, draft=draft, db_draft=db_draft),
        status_code=400,
    )


async def _form(request: Request, context: AdminContext) -> dict[str, str] | Response:
    """A submitted form's fields, or a refusal if it is too large or not from this server."""
    try:
        body = await read_capped_body(request, MAX_FORM_BYTES)
    except BodyTooLarge:
        return PlainTextResponse("Form too large.", status_code=413)
    form = dict(parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True))
    allowed = auth.form_allowed(
        form.get("csrf", ""),
        context.secret,
        request.headers.get("origin"),
        request.headers.get("referer"),
        request.headers.get("host", ""),
        context.settings.admin_host_names,
    )
    if not allowed:
        return PlainTextResponse(
            "This form did not come from this server's own page.", status_code=403
        )
    return form


def _render(
    request: Request,
    context: AdminContext,
    template: str,
    values: dict[str, object],
    status_code: int = 200,
) -> Response:
    """Render a page with what every page needs."""
    values = {
        **values,
        "csrf": auth.csrf_token(context.secret),
        "message": values.get("message") or request.query_params.get("message"),
        "pending_count": len(context.pending.list()),
        "login_set": context.document.admin is not None,
    }
    return TEMPLATES.TemplateResponse(request, template, values, status_code=status_code)


def _optional_float(text: str | None) -> float | None:
    """A number from a form field, or None when it was left empty."""
    text = (text or "").strip().replace(",", ".")
    if not text:
        return None
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text!r} is not a number")
    return value


def _without_credentials(url: str) -> str:
    """A URL with any `user:password@` removed, for showing."""
    parts = urlsplit(url)
    if not parts.username and not parts.password:
        return url
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = host + (f":{parts.port}" if parts.port else "")
    return urlunsplit(parts._replace(netloc=netloc))


def _validation_message(exc: ValidationError) -> str:
    """The first validation error, in words a person can act on."""
    first = exc.errors()[0]
    where = ".".join(str(part) for part in first.get("loc", ()) if part != "__root__")
    return f"{where}: {first['msg']}" if where else str(first["msg"])


def _rounded(value: float | None) -> float | None:
    """Round a duration for display, passing None through."""
    return None if value is None else round(value, 1)
