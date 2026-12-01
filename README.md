# Health Inbox

A Home Assistant app (formerly "add-on") that takes health measurements out
of Home Assistant, stores them in its own SQLite database, and lets a person
assign each measurement to a household member through a web UI.

- Blood pressure from an Omron cuff through [hass-omron](https://github.com/eigger/hass-omron)
- Weight and impedance from a Xiaomi Mi Body Composition Scale (core Xiaomi BLE integration)
- Temperature from a single-value temperature sensor

The app is the system of record. Home Assistant is only the ingestion path.

User documentation, including how to exclude the entities from the recorder
and purge their history, is in [`health_inbox/DOCS.md`](health_inbox/DOCS.md).

## Install

**As a custom repository:** in Home Assistant go to **Settings → Apps → App
store**, open the menu, choose **Repositories**, and add this repository's
URL. Then install **Health Inbox**.

**From the local folder during development:** copy the `health_inbox/`
folder into `/local_apps` on the Home Assistant machine (Samba or SSH app),
then **Check for updates** in the app store.

Then follow [`DOCS.md`](health_inbox/DOCS.md) to configure the devices.

## Design in one page

- **No third-party dependencies.** Python standard library only: `sqlite3`,
  `http.server`, `asyncio`, `string.Template`. The standard library has no
  WebSocket client, so `app/ws.py` implements the small part of RFC 6455 the
  Home Assistant API needs. No JavaScript framework and no build step; the
  UI is plain server-rendered HTML forms with a few lines of optional script.
- **One container** holds the backend, the UI and the database at
  `/data/health.db`.
- **Stores what the device measured.** Pulse pressure, mean arterial
  pressure and the blood pressure category are computed when a page is
  shown.
- **Relative links everywhere**, so the same pages work at
  `http://localhost:8099/` and behind the ingress path prefix.

```
repository.yaml
assets/               icon.svg and logo.svg, the sources of the two PNGs below
health_inbox/
  config.yaml        app manifest: ingress, homeassistant_api, options schema
  icon.png, logo.png shown in the app store and on the app page
  Dockerfile
  run.sh
  app/
    __main__.py      starts the web server and the ingestion task
    config.py        environment and options
    db.py            schema, migrations, queries
    ws.py            WebSocket client (and the server the fake HA uses)
    ha.py            Home Assistant WebSocket session and REST call
    ingest.py        subscription, mapping, catch-up, reconnect
    sources.py       per-kind entity mapping and grouping rules
    present.py       summaries and derived figures
    render.py, web.py, templates/, static/
  tests/
    fake_ha.py       fake Home Assistant: test fixture and dev target
    fixtures/        registry, states, scenarios, state-change sequences
```

## Development

Requires Python 3 only (tested with 3.13 and 3.14). Nothing to install.

```bash
make test
```

### Daily work: the fake Home Assistant

The fake speaks the parts of the Home Assistant WebSocket and REST APIs the
app uses, and replays scenarios for the cuff, the scale and a thermometer
with fresh timestamps and invented values. In one terminal:

```bash
make fake-ha
```

In another:

```bash
make run
```

The UI is at <http://localhost:8099>. Its database is `.local/fake.db`.

### Against the real Home Assistant

The app reads two settings from the environment. Under the Supervisor they
are not set and default to the Supervisor's proxy; no other code path
differs between the two modes.

| Variable | Default | Meaning |
|---|---|---|
| `HA_URL` | `http://supervisor/core` | Base URL. The WebSocket URL is derived from it (`…/api/websocket`). |
| `HA_TOKEN` | `$SUPERVISOR_TOKEN` | Access token. |
| `DB_PATH` | `/data/health.db` | Database file. |
| `OPTIONS_PATH` | `/data/options.json` | The app options (`devices`, `entity_overrides`, `log_level`). |
| `HOST`, `PORT` | `0.0.0.0`, `8099` | Where the UI listens. |
| `ALLOWED_CLIENTS` | empty (anyone) | Comma-separated client addresses allowed to use the UI. `run.sh` sets it to the ingress address `172.30.32.2`. |

1. Copy `.env.example` to `.env` and put a long-lived access token in it.
2. Write `.local/options.json` with your device IDs, in the same shape as
   `health_inbox/tests/fixtures/options.json`.
3. Run `make run-real`. Real readings go to `.local/health.db`.

**Secrets and real data.** The token is full access to Home Assistant. It
lives only in `.env`, which is ignored by git, and the app never logs it.
`.local/` holds real health readings and is ignored too. Fixtures use
invented values only. A coding agent works against the fake and does not
read `.env`. **Purge HA history** acts on the real recorder when the app is
connected to the real instance; the confirmation page names the instance.

### The container

```bash
make image
```

`make run-image` runs it against the fake (start the fake with
`--host 0.0.0.0` first; see the Makefile).

## Adding devices and new kinds of source

**Another device of a kind the app knows** needs no code. Add it under
`devices` in the app options with its Home Assistant device ID and kind. The
app maps its entities at the next start and shows the result on the Settings
page.

**A device from another integration that measures the same thing** (another
brand of scale, say) can usually reuse an existing kind. If the automatic
mapping misses its entities, `entity_overrides` forces each entity to a
metric. This works when the kind's grouping rule fits the device; the table
in [`DOCS.md`](health_inbox/DOCS.md) says what each kind expects.

**A new kind of source** (a glucose meter, an oximeter) is a code change.
All paths are inside `health_inbox/`.

1. **Declare the kind.** Add its name to `KINDS` in `app/config.py` and to
   the `kind` list under `schema` in `config.yaml`. Mention it in
   `translations/en.yaml` and in the tables in `DOCS.md`.
2. **Map entities to metrics.** In `app/sources.py`, add `_Rule` entries
   like `_OMRON_RULES`. Each one says how to recognise the entity for one
   metric: by translation key, by a fragment of the unique ID, or by the end
   of the entity ID. Use them for the new kind in `resolve_mapping`, and
   list the metrics the kind cannot work without in `REQUIRED_METRICS`. Take
   the keys from the integration's source instead of guessing entity IDs.
   Entities that are not ingested but hold the same health values, such as
   derived sensors, go into the mapping's `related` list, which puts them in
   the recorder exclusion and the purge.
3. **Write the grouping rule.** Still in `app/sources.py`, add a `Grouper`
   subclass and register it in `GROUPERS`. Its `kind` attribute is the
   measurement kind that gets stored, such as `blood_pressure`. `on_state`
   receives each state change of a mapped entity and returns the readings
   that are complete. `catch_up` receives the current states after the app
   connects. A rule that has to wait, for a second entity or for values to
   settle, also implements `flush` and `next_deadline`.
   `TemperatureGrouper` is the smallest example.
4. **Choose the dedupe key** in that grouper. Use the device's own
   timestamp as `source_key` if it has one. Otherwise use the triggering
   entity's `last_changed`, set `primary_num` to the main value, and mark a
   reading `uncertain` when it comes from catch-up or out of an
   unknown/unavailable state. The database layer then skips a value Home
   Assistant merely restored.
5. **Add labels and a summary.** In `app/present.py`, add the kind to
   `KIND_LABELS` and `DEVICE_KIND_LABELS`, its metrics to `METRIC_LABELS`,
   and a branch to `summary()`. Without that branch the table still works
   and lists the raw values. Figures computed from stored values go into
   `derived()`, never into the database.
6. **Add tests.** Put state-change sequences into
   `tests/fixtures/sequences`; `test_sources.py` runs every file in that
   folder. A file names the device kind and its metric-to-entity mapping,
   lists timed steps (an `event`, a `snapshot` for catch-up, or a `flush`),
   and gives the readings expected. To see the device in `make run`, add it
   to the fake's `registry.json`, `states.json` and `options.json`, and give
   it a scenario in `tests/fixtures/scenarios`. Use invented values only.

Nothing else changes. The database stores any metric without a schema
change, and the kind filter, the detail page, the CSV export, the recorder
list and the purge pick the new kind up on their own.

## What was checked, and what still needs the real system

Checked against the current developer docs and upstream source (December 2026):

- **Manifest.** `config.yaml` keys, the options schema syntax, `init: false`
  with the s6 base image, `backup: cold`. `build.yaml` is no longer used and
  `BUILD_FROM` is no longer passed, so the Dockerfile names its base image:
  the multi-arch `ghcr.io/home-assistant/base-python:3.14-alpine3.24`
  (amd64 and arm64).
- **Supervisor proxy.** `http://supervisor/core/api/…` for REST. The
  WebSocket proxy is served at both `/core/websocket` and
  `/core/api/websocket`; the app uses the second so one rule derives the
  URL in both modes.
- **Ingress.** Requests come from `172.30.32.2`; the app refuses any other
  client when started by `run.sh`.
- **hass-omron.** Entity keys (`blood_pressure_systolic`,
  `blood_pressure_diastolic`, `heart_rate`, `measurement_timestamp`, the
  flag binary sensors), which sensors are derived or diagnostic, and that
  `measurement_type` (`single` / `truread_average`) is an attribute on every
  measurement sensor. All measurement sensors update from one coordinator
  refresh; the app still waits 2 s after the timestamp changes, because the
  order of the individual state events is not guaranteed. The measurement
  sensors restore their last value after a restart independently of the
  recorder, and catch-up dedupes that by the cuff's timestamp.
- **Xiaomi BLE.** Stabilized weight (`mass_kg`), non-stabilized weight
  (diagnostic, ignored) and impedance keys.
- **The image** builds and the app runs in it with a simulated Supervisor:
  options file, `SUPERVISOR_TOKEN`, a host named `supervisor`, and the
  ingress source address.

Still to do on the real system:

- **Supervisor check.** Install once from `/local_apps` or the app
  devcontainer to confirm the options form, the sidebar panel and ingress.
- **Real entities.** Confirm on the Settings page that every metric of the
  real cuff and scale is mapped. The registry fixture was written from the
  integrations' source, not captured from the devices.
- **Real event order.** With `log_level: debug` the app logs each watched
  state change (entity only, never the value), which shows the order and
  timing of a real reading.

## Icon and logo

`health_inbox/icon.png` (256×256) and `health_inbox/logo.png` (500×200,
transparent background) are rendered from the SVG files in `assets/`. The
logo's wordmark is set in Inter SemiBold; render it on a machine that has
the font, or the fallback font changes its width.
