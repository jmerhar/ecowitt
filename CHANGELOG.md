# Changelog

Every release of Ecowitt Server: the collector image (`ghcr.io/jmerhar/ecowitt`) and, from 2.1.0,
the dashboard image (`ghcr.io/jmerhar/ecowitt-dashboard`), which share one version. Versions follow
[Semantic Versioning](https://semver.org): a major release changes the images' settings or stored
data in a way that needs acting on. Any release can also ask for the Grafana files the station
writes to be written again. Either is listed under *Upgrading*.

## Unreleased

### Changed

- The Grafana page is one page: its settings, the files to load, and the notifications token. The
  Setup tab on the notifications page is gone; the Notifications page lists recorded notifications
  and points to the Grafana page when none are recorded yet.
- The alert files and the dashboard are downloaded as one zip, or as `weather.json`. The separate
  alert file, rule-group and dashboard-paste downloads are gone.
- A removed rule's deletion file stays in place. The station cannot ask Grafana whether the rule
  is gone, so the file is removed by hand once it has taken effect; until then a rule added under
  the same uid is held back and listed on the page.
- Updated dependencies.

### Removed

- Pushing the dashboard and the rules through Grafana's API, and the Grafana connection and its
  service-account token. The station now writes files only.

### Upgrading

- The Grafana connection saved in `config.yaml` is ignored and dropped on the next save. Remove its
  service-account token from Grafana.
- Set the data source uid on the Grafana page: no alert or dashboard file is written until it is set.
- A rule removed before this version has a deletion file that stays in place: remove it by hand once
  the rule is gone from Grafana.

## 3.7.7 — 2026-12-02

### Fixed

- The Setup and Notifications tabs on the notifications page are styled as tabs, with the open one raised.

## 3.7.6 — 2026-12-02

### Fixed

- The app's webhooks record the title and message the ecowitt templates write, rather than
  Grafana's default text.
- The notifications list keeps each entry inside its card, and the Setup and Notifications tabs
  are styled.

## 3.7.5 — 2026-12-02

### Fixed

- A removed rule waits, and the status page says why, while no Grafana connection is saved.
- A rule added again under a uid whose deletion is pending is listed as held back, not skipped
  silently.

## 3.7.4 — 2026-12-02

### Fixed

- A test file that the lint step rejected is formatted. No behaviour changes.

## 3.7.3 — 2026-12-02

### Fixed

- A rule is recorded before its file is written, so an interrupted write is still deleted when the
  rule goes.
- The provisioning files need the data source's uid. No default is assumed, and no file is written
  until it is set.
- A push is refused while the station writes the rules or the dashboard to files.

## 3.7.2 — 2026-12-01

### Fixed

- The app's quiet contact point does not send resolve messages, as the house's quiet route expects.

## 3.7.1 — 2026-12-01

### Fixed

- The app's contact points keep their bearer token. Grafana drops a token read from a file when it
  is kept as a secure setting, so the contacts sent without credentials; the token reference now
  sits in the contact point's settings.

## 3.7.0 — 2026-12-01

### Added

- The Grafana page can write the files Grafana loads for provisioning, into directories the
  station names: one file per alert rule and the notification template and contact points into
  the alert directory, and the dashboard into the dashboard directory. The station writes them
  at startup, after a settings change and hourly. Pushing still works for those who want it.
- Rules and dashboards that Grafana holds from files cannot be pushed over: the page hides the
  push and says why, and the server refuses it.
- The notifications page has a *Setup* tab, shown until the first notification arrives, with the
  files to load and the steps to record notifications.

### Upgrading

- To write the files, name the directories in the *Provisioning files* section of the Grafana
  page. Restart Grafana after the station has written them; Grafana applies file changes at
  startup.
- A removed rule is deleted by a file the station keeps until Grafana confirms it is gone, so the
  Grafana connection (with its token) must stay saved while a deletion is pending.
- Changing the alert directory leaves the rule files in the old directory; remove them there.

## 3.6.2 — 2026-12-01

### Changed

- The *Air the bathroom* alert's description no longer states a 30-minute hold that its rule
  does not have. The rule itself is unchanged.

### Upgrading

- Import the Grafana alert rules again to update the live description. No rule's state changes.

## 3.6.1 — 2026-11-16

### Changed

- The weather model and forecast refresh on [jigkit](https://github.com/jmerhar/jigkit)'s
  scheduler. A refresh that fails unexpectedly is logged as a warning naming the error, with its
  traceback at debug level.
- Updated dependencies.

## 3.6.0 — 2026-11-02

### Changed

- The collector's InfluxDB writing, its spool and replay, the heartbeat and the listeners' rate
  limit, and the dashboard pages' shared pieces, now come from
  [jigkit](https://github.com/jmerhar/jigkit). Readings are written exactly as before, at second
  precision, and a spool left by an earlier version is still replayed.
- On the dashboard, choosing a language in a browser that keeps no site data no longer reloads
  the page into the same language.
- Updated dependencies.

## 3.5.0 — 2026-10-27

### Changed

- A sensor counts as not updating after 12 hours of unchanged readings rather than 6, in the
  *Sensor not updating* alert and on the dashboard: a closed room can hold its readings for over
  six hours. A sensor missing from the station's reports still counts after 15 minutes.
- *Damp room* gives its advice once for all the rooms it applies to, rather than on every room's
  line: the annotation `group` carries the advice, and `item` only the room, its lowest humidity
  and, where airing helps, the humidity it would leave.

### Added

- *Sensor not updating* and *Battery low* carry the label `audience=operator`, so a deployment
  can send alerts about the station's hardware to whoever runs it rather than to the household.

### Upgrading

- Import the alert rules again. To send the hardware alerts to the operator, add a route matching
  `audience=operator` ahead of the one for `app=ecowitt`. A notification template that lists the
  rooms by their `item` should print each `group` once above its rooms, or *Damp room*'s lines
  lose their advice.

## 3.4.1 — 2026-10-24

### Fixed

- On the dashboard's charts with a second axis (wind, rain, sun), the right axis's values sit on
  the grid lines. Both axes are divided into the same number of round steps; a wind direction
  axis runs from 0° to 360° in quarters.

## 3.4.0 — 2026-10-24

### Changed

- The dashboard's rain chart shows the rain that fell in each bar's span (5 minutes to a day,
  depending on the range), worked out from the rise of the console's yearly total.
  It showed the console's running total for the day, which held the morning's rain until
  midnight. The API serves it as the metric `rain.amount`, with the aggregate `increase`.

## 3.3.1 — 2026-10-21

### Fixed

- CI installs the Bruno CLI's dependencies with the same two-week release age as the page's,
  so a package published moments before cannot break the build. 3.3.0's images were never
  published: CI could not install a dependency released, half-finished, minutes before it ran.
  3.3.1 is 3.3.0 with this fix, and its *Upgrading* notes apply.

## 3.3.0 — 2026-10-21

### Fixed

- *Damp room* and the dashboard judge whether airing would dry a room as *Good time to air*
  judges the house: it would bring the room 5 points or more lower. Both used a dew point 2 °C
  above the outdoor one instead, which a cold room misses while airing would still dry it, so
  *Damp room* could call the outside air no drier in the same minute *Good time to air* said it
  was. Its message now gives the humidity airing would bring each room to, and says to heat or
  dehumidify a room that airing would leave at 65% or more. The dashboard's hint of drier air
  ahead asks for the same.
- *Good time to air* says the humidity it gives is the rooms' median.
- Alert messages give gusts in whole units and rain and a damp room's lowest humidity to the
  decimals the dashboard shows, rather than every digit the estimate has (a gust of 63.78 km/h).
- The 10 m gust estimate adds how far the measured gust rose above the measured speed to the
  scaled speed, rather than scaling the whole gust: near the ground gusts rise above the mean by
  about as much at 10 m as lower down. A sheltered 2 m anemometer's gusts came out 1.3 to 1.9
  times a weather model's, and fired *Strong wind* on a moderate breeze. `wind_10m` no longer
  stores the day's strongest gust, which the dashboard takes from the highest of the gusts.
- *Strong wind* fires on gusts above 70 km/h at 10 m, where IPMA starts a yellow wind warning,
  in at least 3 separate minutes of the last 10, rather than on one gust above 60 km/h; the
  dashboard's strong-gust notices use 70 km/h too.

### Added

- Rules that send a resolve message carry its title and sentence, `resolved_title` and
  `resolved`: *Wind easing*, "The wind has eased at Home: gusts above 70 km/h have not
  repeated for over half an hour", rather than the rule's name.

### Upgrading

- To bring stored gusts in line, *Recompute the 10 m wind* on the setup page. Rows written
  before keep their `max_daily_gust_kmh` field, which nothing reads.
- Import the alert rules again. A notification template that builds its own messages can use
  `resolved_title` and `resolved` for resolved alerts.

## 3.2.0 — 2026-10-18

### Added

- The collector records the notifications Grafana sends: a second webhook beside a contact
  point's own delivery posts each one, with a token the Grafana page makes, into a
  `notification` table. A *Notifications* page on the admin listener lists them, filtered by
  span, rule and whether they were sent or resolved, and the Grafana dashboard has a panel of
  them.

### Changed

- The Grafana dashboard's *Sensors* table marks a sensor unchanged for 3 hours orange and for 6
  hours red, as *Sensor not updating* judges it.

### Fixed

- The house reads as aired when at least two thirds of its rooms share the outdoor air (a dew
  point within 0.7 °C of the outdoor one), rather than when every room's dew point lies within
  1 °C of every other's: a kitchen in use or an occupied bedroom stays a degree damper with the
  windows open, and kept a house aired all morning from reading as such. `house` stores the share
  as `outdoor_share_pct`.
- A sensor whose readings stop arriving -- the console drops them rather than repeating them --
  shows as not updating on the dashboard within 15 minutes, and *Sensor not updating* fires for
  it after 15 minutes, rather than after 6 hours of unchanged readings.
- The airing card offers drier air to open the windows for only between 08:00 and 22:00 at the
  station, rather than in the small hours, when the air is often driest and nobody opens one.
- The admin pages' text boxes and links follow the dark theme: the Grafana page's JSON showed
  dark text on white, and its download links the browser's default blue.

### Upgrading

- Import the Grafana dashboard again for its notifications panel, the *Sensors* table's
  thresholds and the airing panels' descriptions, and the alert rules for *Sensor not updating*.
  To record notifications, start recording on the Grafana page and add the webhook
  it describes to each contact point.

## 3.1.0 — 2026-10-17

### Added

- The rooms card warns when windows are likely to mist up overnight: the forecast night air cold
  enough for the inside of double-glazed glass to fall to a room's lowest dew point of the last
  three hours, which a shower's passing steam does not raise.
- An *Air the bathroom* alert, sent at any hour when a room is still damp 40 minutes after a
  shower: its humidity rose 10 points within 10 minutes and has not come back down. One shower
  sends one message, and a room damp enough for *Damp room* is left to that alert.
- A `house` table holds the rooms' median humidity now and after airing, and their median dew
  point and temperature against outdoors, which the dashboard's airing advice reads. With three
  rooms or more it also says whether the house is being aired: `aired` is true while the rooms'
  dew points have converged on each other and on the outdoor one, at close to the outdoor
  temperature. The rooms are the indoor sensor and the channels.
- The Grafana dashboard's airing section shows when the house read as aired, the measures that
  decide it, the rooms' median humidity now and after airing, and each room's temperature
  against outdoors and dew point against the other rooms.
- Each room's `ventilation` row adds its temperature difference from outdoors and its dew point's
  difference from the rooms' median, which show a room aired on its own.

### Changed

- The dashboard's very humid air notice needs 99% outdoors rather than 95%, which a coastal site
  reads on most nights.
- Frost and heat forecast on the dashboard are judged moved by how far the station's outdoor
  temperature has read from its weather model over the last 24 hours.
- The dashboard flags a room as damp once it has stayed at 70% or more for 6 hours, as the *Damp
  room* alert judges it, rather than at any reading of 70%: a bathroom after a shower is not a
  damp room.
- A sensor counts as not updating after 6 hours of unchanged readings rather than 3, in the
  *Sensor not updating* alert and on the dashboard: a still room at night can hold its readings
  for over two hours, and a lost sensor holds them for good.
- *Good time to air* is one message for the house rather than one per room: it fires when the
  rooms' median humidity is 65% or more and airing would bring it 5 points or more lower, for 30
  minutes, and not while the windows already look open. Its message gives the house's humidity
  now and after airing, as it stands when sent.
- *Damp room* counts a room as dry again only once it drops below 65%, so a room hovering at 70%
  no longer clears and fires again on a passing dip; sends no resolve message; is `info`, so quiet
  hours hold it back; and says whether airing would dry the room or it needs heating or a
  dehumidifier.
- While the windows look open, the dashboard's airing card says to close them once the air coming
  in is getting damper, as the *Close the windows* alert does, and otherwise that the house is
  aired enough, instead of that airing would make little difference. A drawing of an open window
  beside its headline, with "Windows open" beneath, says the windows look open; the API gives it as
  `airing.windows_open`.
- *Close the windows* is sent when the windows are open and the air coming in is getting damper:
  the house reads as aired for 30 of the last 40 minutes, and the outdoor dew point has risen
  0.7 °C or more in an hour or the rooms are 4 points above their lowest in 2 hours. It no longer
  advises keeping closed windows shut, which the dashboard's airing card still does; with the
  windows open, the rooms already read what airing predicts, so that rule could not warn while
  they were.
- The dashboard's *Settings* menu opens from a sliders icon instead of the word, which stays as
  the button's name for screen readers and its tooltip.

### Fixed

- A dashboard card's title lines up with the words beside it, as in the *Sensors* card and the
  *Highs and lows* bar: its icon had set its baseline, 2 px above its text's.
- The dashboard's drop-down menus leave room to the right of their arrow, which some browsers
  drew against the border.
- The *Sensors* card's heading and the *Settings* button show no disclosure triangle in Chrome
  before 89 and in Safari, which draw it apart from the list marker the page hides.

### Upgrading

- Import the Grafana dashboard again for its airing panels, and the alert rules for *Close the
  windows*, *Good time to air*, *Damp room* and *Air the bathroom*. The panels, the rules and the
  dashboard's airing advice read the `house` table, which older collectors do not write: upgrade
  the collector with the dashboard.
- Route warnings that carry `resolve_message=off` to a contact point without resolve messages, as
  info alerts with that label already are, so *Air the bathroom* is sent at any hour without a
  resolve message.

## 3.0.0 — 2026-10-15

### Highlights

- **The dashboard in European Portuguese.** The page follows the browser's language or the one
  chosen in its *Settings*, and the API answers in either, with codes beside its words for any
  client to act on.
- **Grafana from the admin listener.** A *Grafana* page renders the dashboard and alert rules for
  the units this server stores, and pushes them into Grafana.
- **Old browsers and wall tablets.** The dashboard runs down to Chrome 59 on Android 4.4, with a
  page that says why if it cannot start.
- **A *Settings* menu for each visitor:** a theme that can turn dark at night, full screen, the
  measured wind instead of the 10 m estimate, and the language.
- **A Bruno collection** with an asserted request for every read endpoint, run in CI.
- **`latest` is the newest release**, and `edge` follows `main`.

### Added

- The dashboard's *Settings* menu offers a *Theme*: as the device (the default), light, dark, or
  *Dark at night*, which turns dark at the station's sunset and light at its sunrise. Opened at
  night, the page starts dark rather than waiting for the station's sunset time.
- The dashboard works in browsers without ES modules, down to Chrome 59 on an Android 4.4 tablet:
  they load a second build of the page, compiled down and polyfilled, and the stylesheet carries
  fallbacks for them. A page that cannot start says why instead of staying blank.
- The dashboard's *Settings* menu offers *Full screen*: it fills the screen at once, and the page,
  added to a home screen from that browser while it is on, opens without the system's bars.
- The dashboard's *Settings* menu offers *Wind at: The sensor*, for a station whose wind is
  estimated at 10 m: the wind card, chart and records then lead with the measured wind, with the
  estimate beneath it on the card. The API's `wind` answer adds `measured_beaufort` and
  `measured_description`, and `/extremes` adds `wind.measured_speed` and `wind.measured_gust`.
- A *Grafana* page on the admin listener writes the Grafana dashboard and alert rules for the
  units this server stores -- field names, thresholds, display units and messages -- to copy or
  download, with the command that loads the rules through Grafana's API. With Grafana's address,
  a service-account token (Editor role) and a data source saved there, it pushes the dashboard,
  the `ecowitt` rule group or both into a folder, each replacing what it sends.
- The dashboard API's `/now` gives codes beside its words, so a client can act on an answer
  without reading its English: each notice adds `items`, each with a `code` and the value, unit,
  time or rooms it names; the pressure trend adds `code`; and `summary_parts` gives the summary
  part by part.
- The dashboard is in European Portuguese as well as English. The page follows the browser's
  language, or the *Language* chosen in its *Settings* menu, with dates and numbers to match. The
  API answers in either: its notices, summary, sky, wind and compass names, metric labels and
  default sensor names, with numbers written the Portuguese way. A request chooses with
  `?lang=pt-PT` or its `Accept-Language`, and each answer says its language in
  `Content-Language`; error messages stay in English. Added to a home screen, the app is
  described in the browser's language.
- `bruno/` holds a [Bruno](https://www.usebruno.com) collection with a request for every read
  endpoint of the dashboard and the admin listener, each asserting its answer, with `local` and
  `example` environments. `make test-bruno` and CI run the dashboard's against test data.

### Changed

- The dashboard's *Units* menu is called *Settings*, since it holds more than units.
- The images' `latest` tag is the newest release; every change to `main` is published as `edge`.
- *Good time to air* gives each room's humidity now and the humidity airing would leave it at,
  instead of how far its dew point is above the outdoor one.
- The dashboard's airing card names the rooms airing would dry as a sentence does, "Kitchen and
  Bathroom", rather than as a list.

### Fixed

- The forecast's daily table draws each row's line straight across: the sky column's sat out of
  line with the others'.
- *Good time to air* no longer ends each room's line with a stray `'`.
- `grafana/alerts.json` spells each rule's hold `keepFiringFor`, as Grafana's provisioning files
  read it: loaded as a provisioning file, the rules lost their hold and resolved the moment a
  condition dipped, sending a message each time.

### Upgrading

- The shipped `docker-compose.yml` pins both images to `:3`. A compose file of your own pinned to
  `:2` stays on 2.x until its tags are changed to `:3`.
- A deployment that pulls `latest` to follow `main` should pull `edge` instead; on `latest` it
  stays on the newest release.
- A client of the dashboard API that sends `Accept-Language` gets the answers' words in
  Portuguese where it asks for it; add `?lang=en` to keep them in English. The fields and codes
  are the same in every language.
- Import `grafana/alerts.json` again for the new *Good time to air* message, or push it from the
  new *Grafana* page.
- To go back to an earlier release after saving a Grafana connection, first remove the
  `grafana:` section from `config.yaml`: an earlier release does not start with a section it
  does not know.

## 2.8.1 — 2026-10-14

### Changed

- The shipped `docker-compose.yml` pulls the images' major line (`:2`) instead of `latest`, so
  `docker compose pull` never brings a release that needs something done on upgrading.

## 2.8.0 — 2026-10-14

### Added

- The version is shown on the collector's status page and in `/api/status`, and by the dashboard
  in `/api/v1/meta` and its page's footer.
- Images are published under their version (`2.8.0`, `2.8` and `2`) as well as `latest` and the
  commit, so a deployment can follow a release line instead of every change, and each release has
  a GitHub release with its notes.
- This changelog, and `bin/release.sh`, which cuts a release.

## 2.7.1 — 2026-10-14

### Fixed

- "Very humid" outdoors beside "the outside air is drier" read as a contradiction. The outdoor
  notice says it is outside; the airing card, the rooms table and the *Good time to air* alert say
  the outside air holds less (or more) water, and what it would do once warmed indoors.
- Keeping the windows closed is advised only when airing would leave the rooms at 65% or more
  *and* at least 5 points damper than they are. A 1-point margin, within two sensors' error, sent
  *Close the windows* for rooms at 69% that would have settled at 70%. The airing card and the
  rooms table's colours treat a smaller change either way as none.
- *Close the windows* is not sent while any room would be dried by airing, which *Good time to
  air* announces instead, as the dashboard has always given airing precedence. Its message gives
  whole percentages.

### Upgrading

- Import `grafana/alerts.json` again for the alert changes.

## 2.7.0 — 2026-10-14

### Added

- **Weather forecast**, opt-in per station on the setup page (*Store the model's forecast too*):
  the station's weather model's forecast for the next 7 days, fetched hourly into the `forecast`
  and `forecast_daily` tables, each row tagged with how far ahead it was made (`lead`). It needs
  InfluxDB 3 Enterprise, or InfluxDB 3 Core with a `--query-file-limit` well above its default of
  432, which Core otherwise reaches within a day.
- The dashboard's **Forecast** section: the next 24 hours as a strip (sky, temperature, humidity,
  chance of rain, wind) and the days ahead as a table (low, high, rain, humidity, gusts), from
  `GET /api/v1/stations/{id}/forecast`.
- The cards warn of what the forecast says is coming: rain likely within six hours, frost or heat
  within the day, gusts over 60 km/h, and the hour drier air arrives while airing would not help.
- A **Forecast** row in the Grafana dashboard: the next 48 hours whatever range is chosen, and a
  table of the next 7 days.
- The status page shows the forecast fetch's health.

### Changed

- The chart range is chosen from a dropdown at every width, beside the chart tabs.

## 2.6.0 — 2026-10-13

### Added

- Outdoor humidity and dew point are shown as bars coloured by level, the dew point on a −5 to
  25 °C comfort scale.
- Chart ranges of 1, 3, 6 and 12 hours, the shorter ones charting every report.

### Changed

- On phones the chart ranges are a dropdown.

## 2.5.0 — 2026-10-13

### Added

- **Wind at 10 m**: each station's anemometer height and surroundings on the setup page give a
  factor by the logarithmic wind profile, and every report's wind is also stored in a `wind_10m`
  table, scaled by it. While the cups stall below 1 m/s, the weather model's wind can stand in (a
  per-station switch, on by default).
- The dashboard, its API and Grafana lead with the 10 m wind, with the measured wind beside it;
  the status page compares the model's wind with the 10 m estimate.
- A recompute on the setup page applies a station's factor to its stored history, from a chosen
  moment or from the first reading, with progress on the status page.

### Changed

- The *Strong wind* alert and the dashboard's strong-gust notice judge the 10 m gust, the height
  their 60 km/h threshold is meant for. A station with no height set is unaffected.
- The API's `wind.speed` and `wind.gust` series are the 10 m estimates; `wind.measured_speed` and
  `wind.measured_gust` chart the measurement.

### Upgrading

- Import `grafana/weather.json` and `grafana/alerts.json` again: both read `wind_10m`.

## 2.4.1 — 2026-10-12

### Fixed

- Keeping the windows closed was advised whenever airing would not help, even with the rooms at
  60% and airing taking them to 59%. It is advised only when airing would leave the rooms at 65% or
  more and damper than they are; the *Close the windows* alert asks the same.
- The wind and rain cards are marked by the strongest gust and heaviest rain of the last ten
  minutes, as the alerts are, instead of flickering with each report.
- The airing card says plainly what airing would do to the rooms' humidity.

### Upgrading

- Import `grafana/alerts.json` again.

## 2.4.0 — 2026-10-12

### Added

- The dashboard can be added to a phone's or tablet's home screen as an app.
- The rooms table sorts by any column, remembering the order.
- A plain click on a chart's legend entry picks out that line; Cmd or Ctrl and a click shows or
  hides it.

### Changed

- The airing card shows the rooms' humidity now and after airing in large numbers.

### Fixed

- On Safari before 17, charts answered 422 and the cards were misaligned.

## 2.3.0 — 2026-10-11

### Added

- **Weather model**: every 15 minutes, for each station with coordinates, Open-Meteo's values
  for the location are stored in the `model` table, catching up on up to a week missed. Each
  station chooses its model on the setup page (best for the location by default, a named one, or
  off).
- The status page compares the model with the station, saying which differences are beyond the
  usual; the absolute-pressure check reads the same values.
- Grafana draws the model dashed beside the station's readings, and plots the outdoor temperature
  and wind direction minus the model's.
- The dashboard shows the sky the model gives, with an icon, and its charts can draw the model's
  values dashed (*Model*). The page credits Open-Meteo and lists the licences of what it bundles.
- Weather codes are stored as integers.

## 2.2.0 — 2026-10-11

### Added

- The dashboard leads with airing advice for the whole house, and the rooms table shows the
  humidity each room would settle at if aired.
- Cards are edged and labelled when something deserves attention: frost risk from 5 °C, heat,
  very humid or dry air, strong gusts, heavy rain, pressure falling fast, very high UV, rooms that
  are cold, hot, damp or dry, and sensors needing attention. Cards, charts and highs and lows have
  icons.
- The status page is about whether everything works: the health of reports, writes, the spool,
  the heartbeat and the settings sent for the dashboard, with each console's model, firmware,
  radio band, interval and clock, and every value of its latest report.

### Changed

- The dashboard's extremes are called *Highs and lows*, with a tile per room.

## 2.1.0 — 2026-10-11

### Added

- **Public dashboard**, a second image (`ghcr.io/jmerhar/ecowitt-dashboard`): a read-only JSON API
  (`/api/v1`) over what the collector stores and a page built on it, showing a station at a glance,
  its rooms with airing advice, charts from a day to a year, and highs and lows. It is set up on a
  first-run page that writes `/data/dashboard.yaml`, and reads stations from what the collector
  publishes.
- A *Close the windows* alert, sent when airing would not dry the house.
- Alerts about several rooms state their headline once and list the rooms; *Damp room* and *Good
  time to air* are sent at most daily.
- The console's fixed sensors are named (Barometer, Rain gauge, Wind sensor) wherever no name was
  given.

### Fixed

- Alert values no longer show −99 for a room that has stopped meeting the condition.
- The rain gauge and light sensor are no longer flagged as not updating through a dry night.

## 2.0.0 — 2026-10-10

### Added

- The database is set up on the setup page: choose InfluxDB 3 or 2.x, enter its settings, test
  the connection, and save; a change applies without a restart. A fresh install opens on the setup
  page and needs nothing in its compose file.
- Each station's settings are published to the database as `station_info` rows, with a time zone
  taken offline from its coordinates unless one is entered.
- Grafana shows each station's settings, with links reopening the dashboard in the station's time
  or the browser's.

### Changed

- The spool holds rows as JSON, so a backlog survives the database being set up or changed.
- `/api/status` reports the database as `database` instead of `influx`, with secrets reduced to
  whether they are set.
- The server starts with `python -m ecowitt.collector`; the image does so already.

### Removed

- The `INFLUX_*` environment variables.

### Upgrading

- Enter the database connection on the setup page, then remove the `INFLUX_*` variables (and any
  token secret mounted for them) from the compose file. Reports received before that are kept in
  the spool and written once the database is set.
- Line-protocol files left in the spool by 1.x are set aside in `spool/rejected/`, not replayed.
- Anything reading `/api/status` reads `database` in place of `influx`.

## 1.0.0 — 2026-10-10

The first stable release.

### Added

- `ADMIN_HOSTS` names the host names the admin listener answers; any other gets 421, so a site
  cannot rebind its own domain to the admin listener.

### Changed

- The station's reply is sent before its report is handled, so a slow database no longer holds
  it, and a known PASSKEY answers no slower than an unknown one.
- The PASSKEY fingerprint shown on the setup page and in the log is keyed with the server's
  secret, so it cannot be reversed to the PASSKEY.
- The shipped container runs with a read-only root filesystem and no capabilities.

### Fixed

- Request headers and connections are bounded on both listeners.
- The spool's replay loop and the heartbeat survive unexpected errors; a malformed `INFLUX_URL`,
  or InfluxDB 2.x without `INFLUX_ORG`, stops startup with the reason.
- Admin pages cope with names and values containing quotes, line breaks, `nan` or `inf`;
  derivations ignore impossible temperatures; line breaks are kept out of line protocol.
- The shipped compose file forwards every documented setting.

### Upgrading

- Behind a reverse proxy, add the host name the admin pages are reached by to `ADMIN_HOSTS`.

## 0.6.0 — 2026-10-09

### Added

- A heartbeat: `HEARTBEAT_URL` is called after readings are written, at most once per
  `HEARTBEAT_INTERVAL_SECONDS`, so one push monitor covers the console, the server and the
  database.
- Grafana alert rules for the house and the weather: airing, damp rooms, silent sensors, low
  batteries, cold and hot rooms, strong wind, heavy rain and falling pressure. The dashboard lists
  those firing.

### Fixed

- Silent sensors stay flagged, measured against the station's last report, and the weather alerts
  no longer flap at their thresholds.

## 0.5.0 — 2026-10-09

### Added

- A Grafana dashboard for the stored readings: current conditions, airing per room, indoor and
  outdoor history, and station health.

## 0.4.0 — 2026-10-09

### Added

- The status page shows wind, rain, sun and every other sensor, not only temperature and humidity.

### Changed

- The batteries of outdoor arrays (WS69, WS80, WS90) carry `sensor=outdoor`, so they appear with
  the outdoor readings. A WS69's battery series stored before splits at this change.

## 0.3.0 — 2026-10-09

### Added

- The status and setup pages: adopt a reporting console without ever seeing its PASSKEY, edit
  names, coordinates and altitude (with an elevation lookup and the browser's location), set the
  units, and set an optional login. Changes apply without a restart.
- Pressure calibration checks with the fix for the console's own settings: relative against the
  server's reduction, absolute against sudden steps, and absolute against a weather model's
  surface pressure.

### Fixed

- The status page showed a sea-level pressure's temperature source in place of the pressure.

## 0.2.0 — 2026-10-09

### Added

- A bounded on-disk spool: reports InfluxDB cannot take are kept and replayed in arrival order,
  across restarts. Reports InfluxDB refuses outright are set aside rather than retried.

## 0.1.0 — 2026-10-09

The first release: a collector for the reports an Ecowitt console uploads.

### Added

- A public listener carrying only the upload route, rate limited per address, and an admin
  listener for status and health, in one container.
- Reports from the stations in `/data/config.yaml` are converted to the operator's units, given
  derived values (dew point, absolute humidity, airing advice, sea-level pressure, staleness), and
  written to InfluxDB 3 or 2.x.
- 415 known report keys mapped to tables and units; unknown keys are kept, not dropped.
