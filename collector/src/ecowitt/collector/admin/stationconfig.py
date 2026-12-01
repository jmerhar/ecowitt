"""The configuration file: which stations may report, and what each is called.

`/data/config.yaml` holds what describes the stations rather than the deployment -- the PASSKEY
allowlist, display names, altitudes and unit preferences -- because none of it is pleasant as
environment variables. It is plain YAML so it can be written by hand:

    units:
      temperature: c
    stations:
      - name: Home
        passkey: 0123456789ABCDEF0123456789ABCDEF
        altitude_m: 180
        latitude: 52.37        # optional; enables the weather model and absolute-pressure check
        longitude: 4.90
        weather_model: best_match   # or off, or any model Open-Meteo serves
        weather_forecast: true      # also store its 7-day forecast, hourly (off by default)
        anemometer_height_m: 2      # optional; with wind_surroundings, wind is estimated at 10 m
        wind_surroundings: gardens  # none, open, gardens or sheltered
        wind_model_fallback: true   # the weather model's wind while the cups are too slow to turn
        sensors:
          indoor: Lounge
          ch1: Bathroom

Names, altitude and sensor names are per station, because `ch1` at one house is not `ch1` at
another. Units are shared: one database should not hold one station in °C and another in °F.

The setup page edits this file too. Saving from it rewrites the file whole, so comments added
by hand do not survive a save; the values do.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from ecowitt.collector.admin import grafana, timezones
from ecowitt.core import weathermodel, windheight
from ecowitt.core.preferences import Preferences
from ecowitt.core.store import settings
from ecowitt.core.units import Units

logger = logging.getLogger(__name__)


class ConfigError(Exception):
    """Raised when the configuration file exists but cannot be used."""


class StationEntry(BaseModel):
    """One station, as written in the file."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    #: The console sends it on every report; it is the MD5 of the console's MAC address.
    passkey: str = Field(min_length=1)
    #: Below the Dead Sea's shore to above the highest summit; outside it the sea-level
    #: reduction is meaningless, and far enough outside it divides by zero.
    altitude_m: float | None = Field(default=None, ge=-500, le=9000)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    #: An IANA zone name. Left out, it is taken from the coordinates when there are some.
    timezone: str | None = None
    #: The Open-Meteo model stored beside the readings while there are coordinates, or `off`.
    weather_model: str = Field(default=weathermodel.DEFAULT_MODEL, pattern=r"^[a-z0-9_]{1,64}$")
    #: Whether the weather model's forecast is stored too. Off unless chosen: InfluxDB 3 Core,
    #: which does not compact its files, soon refuses to read it back (see the README).
    weather_forecast: bool = False
    #: The anemometer's height above the ground, and what surrounds it: together they give the
    #: factor wind is scaled by to estimate it at the standard 10 m (`windheight`).
    anemometer_height_m: float | None = Field(
        default=None, ge=windheight.MIN_HEIGHT_M, le=windheight.MAX_HEIGHT_M
    )
    wind_surroundings: Literal["none", "open", "gardens", "sheltered"] = windheight.NONE
    #: Whether the weather model's wind stands in for the estimate while the cups stall.
    wind_model_fallback: bool = True
    sensors: dict[str, str] = Field(default_factory=dict)
    #: Calibration warnings the operator has acknowledged, by kind, with the error at the time.
    #: A warning stays hidden only while the error stays close to that value.
    dismissed: dict[str, float] = Field(default_factory=dict)

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str | None) -> str | None:
        """Refuse a zone name this system does not know, rather than store a typo."""
        if value is not None and not timezones.is_zone(value):
            raise ValueError(f"{value!r} is not a time zone name, such as Europe/Lisbon")
        return value


class StoreEntry(BaseModel):
    """The database readings are written to: a kind and that kind's declared settings.

    The settings sit beside `kind` in the file -- `url`, `database`, `token` for InfluxDB 3 --
    and are checked against the kind's declarations in `ecowitt.core.store.settings`.
    """

    model_config = ConfigDict(extra="allow")

    kind: str

    @model_validator(mode="after")
    def _declared(self) -> Self:
        """Refuse settings the kind does not declare, or that it would not accept."""
        found = settings.problems(self.kind, self.connection)
        if found:
            raise ValueError("; ".join(found))
        return self

    @property
    def connection(self) -> dict[str, str]:
        """The settings beside `kind`, as text."""
        return {k: str(v) for k, v in (self.model_extra or {}).items()}


class AdminLogin(BaseModel):
    """The optional login guarding the admin interface. Only a hash of the password is kept."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1)
    password_hash: str = Field(min_length=1)


class GrafanaEntry(BaseModel):
    """The Grafana the Grafana page pushes the dashboard and alert rules to, and its token."""

    model_config = ConfigDict(extra="forbid")

    url: str
    token: str
    #: The data source's name in Grafana.
    datasource: str = grafana.FILE_DATASOURCE
    folder: str = "Weather"
    #: Its uid, as Grafana gave it when the connection was saved: what the rules offered for
    #: copying name. A push looks the name up afresh.
    datasource_uid: str | None = None

    @model_validator(mode="after")
    def _declared(self) -> Self:
        """Refuse a connection the Grafana settings would not accept."""
        found = settings.check(
            grafana.SETTINGS, self.model_dump(exclude={"datasource_uid"}), "Grafana"
        )
        if found:
            raise ValueError("; ".join(found))
        return self


class ProvisioningEntry(BaseModel):
    """Where the provisioning files are written for Grafana to load, and how they name Grafana."""

    model_config = ConfigDict(extra="forbid")

    #: A directory Grafana loads alert rule files from. Nothing is written when unset.
    alerts_dir: str | None = None
    #: A directory Grafana loads the dashboard from. Nothing is written when unset.
    dashboards_dir: str | None = None
    #: The top-level folder the rules are provisioned into.
    folder: str = "Weather"
    #: The InfluxDB data source's uid, as Grafana gives it (not its name). The rule files read it;
    #: none are written until it is set.
    datasource: str = ""
    #: Where Grafana reaches this server's notification recording.
    webhook_url: str = "http://ecowitt:2552/api/notifications"
    #: The file Grafana reads the recording token from, through `$__file{...}`.
    token_file: str = "/etc/grafana/ecowitt-recorder-token"

    @model_validator(mode="after")
    def _checked(self) -> Self:
        """Refuse values that would not make a valid file, or that name a relative path.

        The token file is written inside a `$__file{...}` reference, so it may hold nothing that
        would end or change that reference.
        """
        for attribute in ("alerts_dir", "dashboards_dir"):
            path = getattr(self, attribute)
            if path is not None and not path.startswith("/"):
                raise ValueError(f"{attribute} must be an absolute path")
        if not re.fullmatch(r"/[A-Za-z0-9._/-]+", self.token_file):
            raise ValueError("token_file must be an absolute path of letters, digits and ._/-")
        if not re.fullmatch(r"https?://[A-Za-z0-9._:/-]+", self.webhook_url):
            raise ValueError("webhook_url must be an http or https address")
        if not re.fullmatch(r"[A-Za-z0-9._ -]+", self.folder):
            raise ValueError("folder may hold letters, digits and . _ - and spaces")
        if self.datasource and not re.fullmatch(r"[A-Za-z0-9._-]+", self.datasource):
            raise ValueError("datasource may hold letters, digits and . _ -")
        return self


class NotificationsEntry(BaseModel):
    """The token Grafana's webhook records notifications with. Only its hash is kept."""

    model_config = ConfigDict(extra="forbid")

    token_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class ConfigDocument(BaseModel):
    """The whole file. Unknown keys are refused, so a misspelt one is not silently ignored."""

    model_config = ConfigDict(extra="forbid")

    units: Units = Field(default_factory=Units)
    store: StoreEntry | None = None
    stations: list[StationEntry] = Field(default_factory=list)
    admin: AdminLogin | None = None
    grafana: GrafanaEntry | None = None
    provisioning: ProvisioningEntry | None = None
    notifications: NotificationsEntry | None = None

    @model_validator(mode="after")
    def _unique(self) -> Self:
        """Refuse two stations sharing a name or a PASSKEY.

        A shared name would merge two stations' series; a shared PASSKEY would make which entry
        a report belongs to depend on the order of the file.
        """
        for attribute in ("name", "passkey"):
            values = [getattr(s, attribute) for s in self.stations]
            if len(values) != len(set(values)):
                raise ValueError(f"two stations share a {attribute}")
        return self

    def station(self, name: str) -> StationEntry | None:
        """The entry with this name, if there is one."""
        return next((s for s in self.stations if s.name == name), None)


@dataclass(frozen=True)
class Station:
    """A station allowed to report, with the preferences its readings are processed under."""

    name: str
    preferences: Preferences
    _passkey: str
    latitude: float | None = None
    longitude: float | None = None
    #: The configured zone, or the one the coordinates fall in, or None.
    timezone: str | None = None
    dismissed: dict[str, float] = field(default_factory=dict)
    weather_model: str = weathermodel.DEFAULT_MODEL
    weather_forecast: bool = False

    def matches(self, passkey: str) -> bool:
        """Whether a report's PASSKEY is this station's, compared in constant time."""
        return hmac.compare_digest(self._passkey.encode(), passkey.encode())

    @property
    def located(self) -> bool:
        """Whether both coordinates are known."""
        return self.latitude is not None and self.longitude is not None

    @property
    def model(self) -> str | None:
        """The weather model fetched for this station, or None when it has none."""
        return (
            self.weather_model if self.located and self.weather_model != weathermodel.OFF else None
        )

    @property
    def forecast_model(self) -> str | None:
        """The weather model whose forecast is stored for this station, or None."""
        return self.model if self.weather_forecast else None


@dataclass(frozen=True)
class StationConfig:
    """Every configured station."""

    stations: tuple[Station, ...] = ()

    def lookup(self, passkey: str) -> Station | None:
        """The station a PASSKEY belongs to, or None if it belongs to none.

        Every entry is compared, so the time taken does not depend on which one matched.
        """
        found = None
        for station in self.stations:
            if station.matches(passkey):
                found = station
        return found

    def get(self, name: str) -> Station | None:
        """The station with this name, if there is one."""
        return next((s for s in self.stations if s.name == name), None)

    @property
    def names(self) -> list[str]:
        """The configured station names, for display. Never the PASSKEYs."""
        return [s.name for s in self.stations]


def load_document(path: Path) -> ConfigDocument:
    """Read the configuration file, or return an empty document if there is none.

    A missing file is the normal state of a fresh install and accepts no reports. A file that
    exists but is malformed is an error, raised with the reason: running on with no stations
    would discard every report while looking healthy.
    """
    if not path.exists():
        logger.warning("no configuration at %s: no station's reports will be accepted", path)
        return ConfigDocument()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return ConfigDocument.model_validate(raw)
    except (yaml.YAMLError, ValidationError, ValueError, TypeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def save_document(path: Path, document: ConfigDocument) -> None:
    """Write the configuration file atomically, readable by its owner only.

    Owner-only because it holds every station's PASSKEY, the database token and the admin
    password's hash.
    Written to a temporary file and renamed into place, so a crash mid-save leaves the old
    file intact rather than a truncated one that would stop the server starting.
    """
    data = document.model_dump(mode="json", exclude_none=True)
    for station in data.get("stations", []):
        for empty in [k for k in ("sensors", "dismissed") if not station.get(k)]:
            station.pop(empty, None)
    header = (
        "# Ecowitt Server configuration. Holds PASSKEYs and a database token: keep it private.\n"
    )
    text = header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def build(document: ConfigDocument) -> StationConfig:
    """The runtime form of a configuration document."""
    return StationConfig(
        tuple(
            Station(
                name=entry.name,
                preferences=Preferences(
                    units=document.units,
                    names=dict(entry.sensors),
                    altitude_m=entry.altitude_m,
                    wind_factor=windheight.factor(
                        entry.anemometer_height_m, entry.wind_surroundings
                    ),
                    wind_model_fallback=entry.wind_model_fallback,
                ),
                _passkey=entry.passkey,
                latitude=entry.latitude,
                longitude=entry.longitude,
                timezone=entry.timezone or timezones.zone_at(entry.latitude, entry.longitude),
                dismissed=dict(entry.dismissed),
                weather_model=entry.weather_model,
                weather_forecast=entry.weather_forecast,
            )
            for entry in document.stations
        )
    )


def load(path: Path) -> StationConfig:
    """Read the configuration file into its runtime form. See `load_document`."""
    return build(load_document(path))
