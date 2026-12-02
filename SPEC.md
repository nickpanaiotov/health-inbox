# Health Inbox — project context and spec

This file is the working context for building **Health Inbox**, a Home Assistant app (formerly "add-on") that takes health measurements out of Home Assistant, stores them in its own SQLite database, and lets a person assign each measurement to a household member through a web UI.

Read the whole file before writing code. It describes the app as built (version 0.5.2). The assumptions the first draft marked **Verify** have since been checked against the current Home Assistant developer docs and the source of the integrations (December 2026), and the text states what was found. A **Verify** mark that remains means the point has not yet been confirmed on the running system. [Build order and status](#build-order-and-status) lists what is still open.

## Ground rules

- **Dependencies.** Keep third-party dependencies to a minimum. Prefer the Python standard library and what the Home Assistant base image already ships. **Do not add any third-party dependency (Python package, JS library, CSS framework, base image change) without explicit approval from the owner.** When one seems necessary, stop, explain why the standard library is not enough, name the package and version, and wait for a yes. The app currently has no third-party dependency at all (see [Stack](#stack)).
- **One copy of the data.** The app is the system of record. Home Assistant is only the ingestion path; the app's job includes making sure HA does not keep a history of these values (see [Removing the data from Home Assistant](#removing-the-data-from-home-assistant)).
- **Store what the device measured, nothing derived.** Derived figures (mean arterial pressure, pulse pressure, BP category, BMI, body fat estimates) are computed at display time, never stored.
- **Scope.** The app exists to bring the household's Bluetooth devices, the cuff and the scale, together in one place. A device that is served well enough by its own app is left to that app. Temperature was supported in versions 0.1 to 0.3 and removed for this reason (see the hardware table).
- **Out of scope for now:** encryption at rest, native phone apps, Android Health Connect / Samsung Health sync, charts, authentication beyond what HA ingress provides, multi-household. Do not build hooks for these speculatively; keep the data model clean enough that they can be added later. Apple Health is in scope since 0.5.0, through a shortcut on the phone (see [Phone sync](#phone-sync)).

## Background: the hardware already in place

| Source | Device | How it reaches HA |
|---|---|---|
| Blood pressure | Omron Evolv, model code **HEM-7600T-E** (European HEM-7600T) | [hass-omron](https://github.com/eigger/hass-omron) custom integration, over an ESPHome Bluetooth proxy (ESP32-WROOM-32). Example entity: `sensor.hem_7600t_e_21e8_measured_at`. |
| Weight / body composition | Xiaomi Mi Body Composition Scale, model **XMTZC02HM** | Core HA **Xiaomi BLE** integration (passive advertisements, same proxy). |
| Temperature | Withings Thermo | **Not collected.** The first draft planned a generic single-value HA sensor, and versions 0.1 to 0.3 supported one. The household's thermometer turned out to be a Withings Thermo, which reaches HA only through the Withings cloud integration, and the Withings app serves it well enough. The temperature kind was removed in 0.4.0. |

Facts about these sources that matter for ingestion:

- **Omron cuff.** The cuff is read by polling (5-minute scheduled poll plus a "fast read" HA automation triggered when the cuff starts advertising; that automation stays in HA and is not this app's concern). Each successful read updates a group of sensors together: systolic, diastolic, pulse, a measurement timestamp (`…_measured_at`, the cuff's own clock, kept in sync by hass-omron), measurement type (a `measurement_type` attribute on every measurement sensor, `single` or `truread_average`), and flag binary sensors (irregular pulse, body movement, cuff fit; some models add improper position and low battery). The cuff-fit sensor is `on` when the cuff was too loose. hass-omron also exposes derived sensors (pulse pressure, estimated MAP, shock index, rate pressure product, BP category) and diagnostics (signal strength, duration, last failure, failure count, last readout, connection, data pending, time sync required, pairing mode). **Ignore derived and diagnostic entities.** If hass-omron "users" are set up for the cuff, each user is a sub-device with its own copies of the sensors; the cuff's own device, whose sensors show every measurement, is the one to watch. The Devices page marks a user's sub-device as "part of" the cuff. Each poll delivers only the newest record, so two measurements taken back to back can lose the first one; this is a known limit, not something the app can fix.
- **Xiaomi scale.** No device timestamp. A weighing produces a non-stabilized mass (ignore), a stabilized mass, and, only if the person stays on the scale until the display turns off, an impedance value a few seconds later. The scale does not know who is standing on it.
- **Entity names.** Only `sensor.hem_7600t_e_21e8_measured_at` is confirmed. The app hard-codes no entity ID: it resolves the entities of each watched device from the HA device and entity registries (see [Ingestion](#ingestion)). The keys it matches on were taken from the source of hass-omron and of the core Xiaomi BLE integration. On the real system (version 0.3.0) the Devices page detects the real cuff as a blood pressure monitor and the real scale as a scale. **Verify** on each device's Sensors page that every metric is mapped.

## Packaging

A Home Assistant app in its own Git repository, installable as a custom app repository (or from the local `/local_apps` folder, formerly `/addons`, during development).

- One container holds the backend, the server-rendered frontend, and the SQLite database.
- Database at `/data/health.db`. `/data` is persistent and is included in HA backups (that copy is intended). The manifest sets `backup: cold`, so the Supervisor stops the app while a backup is taken and the copied file is consistent.
- UI served through **ingress** on port 8099, with a sidebar panel (icon `mdi:heart-pulse`, title "Health"). Ingress means HA handles login. Ingress requests come from `172.30.32.2`; `run.sh` sets `ALLOWED_CLIENTS` to that address and the app refuses every other client. The panel is shown to administrators only, the manifest default (`panel_admin`).
- `homeassistant_api: true` so the app can use the HA WebSocket and REST APIs with the Supervisor-provided `SUPERVISOR_TOKEN`.
- A second port, `8098/tcp`, is published to the home network for [phone sync](#phone-sync). It is a separate listener that serves nothing but the token-protected sync calls, and it does not apply the ingress allow-list. The user can clear the port under the app's Network settings to turn phone sync off.
- Target architectures: `aarch64` and `amd64`.
- The user's options arrive in `/data/options.json`. The only option is `log_level`. Which devices to collect from, and any sensor set by hand, are chosen inside the app, because the options form cannot offer lists of Home Assistant's devices or entities. The schema is in `config.yaml`; the name and description shown in the options form are in `translations/en.yaml`.

What the developer docs and the Supervisor source say, as used here:

- **Manifest.** `config.yaml` with `init: false`, because the base image brings its own s6 init. `run.sh` starts with `#!/usr/bin/with-contenv bashio`.
- **Base image.** `build.yaml` is no longer read and `BUILD_FROM` is no longer passed (Supervisor 2026.04), so the Dockerfile names its base image in `FROM`: the multi-arch `ghcr.io/home-assistant/base-python:3.14-alpine3.24`, pinned. It already contains tzdata and bashio. Changing it counts as a dependency change under the ground rules.
- **Supervisor endpoints.** REST at `http://supervisor/core/api/…`. The WebSocket proxy is served at both `ws://supervisor/core/websocket` and `ws://supervisor/core/api/websocket`; the app uses the second, so one rule derives the WebSocket URL from the base URL in both modes (see [Development](#development)).
- **Ingress.** It adds an `X-Ingress-Path` header, which the app does not need because every link is relative.
- **Repository format.** The Git repository must use the SHA-1 object format. The Supervisor fetches repositories with GitPython, which can clone a SHA-256 repository but fails to update one, so an installed app never sees a new version. The first repository was SHA-256 and was replaced for this reason; GitHub cannot convert one in place. Pull requests 1 to 4, which the merge commits name, are in the old repository, `health-inbox-old`.

The image has been built and run against a simulated Supervisor (options file, `SUPERVISOR_TOKEN`, a host named `supervisor`, the ingress source address). The app has also run on a real Supervisor: it accepted the manifest and rendered the options form (0.1.0), updated through the repository, and served the Devices page behind ingress (0.3.0).

Repository layout:

```
repository.yaml
README.md              # overview, install, development
SPEC.md                # this file
Makefile               # test, fake-ha, run, run-real, image, run-image
.env.example           # HA_URL and HA_TOKEN for running against the real HA
assets/                # icon.svg and logo.svg, the sources of the two PNGs below
shortcut/              # a readable copy of the iPhone shortcut that phones add from its iCloud link
health_inbox/
  config.yaml          # app manifest: ingress, homeassistant_api, options schema
  Dockerfile
  run.sh
  DOCS.md              # user documentation (the app's Documentation tab)
  CHANGELOG.md
  translations/en.yaml # labels for the options form
  icon.png             # 256x256, shown in the app store and on the app page
  logo.png             # 500x200, transparent, shown on the app page
  app/
    __main__.py        # starts web server + ingestion task
    config.py          # environment variables and options
    db.py              # schema, migrations, queries
    ws.py              # WebSocket client, and the server the fake HA uses
    qr.py              # QR code generator, for the pairing code
    sync.py            # phone sync API and its listener
    ha.py              # HA WebSocket session and the REST call
    ingest.py          # subscription, device list and detection, catch-up, reconnect
    sources.py         # per-kind detection, mapping and grouping rules (blood_pressure, body_composition)
    present.py         # summaries, derived figures, time formatting
    render.py          # string.Template rendering with HTML escaping
    web.py             # routes
    templates/         # server-rendered HTML
    static/            # style.css, app.js
  tests/
    fake_ha.py         # fake Home Assistant: test fixture and dev target
    fake_phone.py      # does what the phone's shortcut does: test fixture and dev tool
    shortcut_runner.py # runs the shortcut file's actions step by step, for the tests
    fixtures/          # registry, states, scenarios, state-change sequences
    test_*.py
```

`shortcut/` is outside `health_inbox/` because it is no part of the container: it is for the phone.

## Stack

Python 3 in the HA Python base image, using the standard library only. Tested with Python 3.13 and 3.14.

- **Web server:** `http.server.ThreadingHTTPServer`, running in its own thread.
- **WebSocket client:** `app/ws.py`. The standard library has none, so this module implements the part of RFC 6455 the HA API needs on asyncio streams: text messages, fragmentation, ping/pong and close, with no extensions. It also holds the small server the fake HA uses.
- **Templates:** `string.Template` files in `app/templates/`, filled by `app/render.py`, which HTML-escapes every value that is not already markup.
- **Frontend:** plain HTML forms with full page reloads. One small script, `static/app.js`, adds "select all" and assign-on-change; every action works without it.
- **HA REST call:** `urllib.request`, with proxy settings from the environment ignored so the token is never sent to a proxy.
- **QR codes:** `app/qr.py`. The standard library has no QR encoder, so this module implements byte mode, levels L and M, all 40 versions, the standard masks and SVG output. It was checked against two independent decoders.
- **Database:** `sqlite3`. No ORM. No frontend build toolchain.

The first draft proposed aiohttp, Jinja2 and htmx. None was approved or used. Adopting any of them later needs approval under the ground rules.

## Data model

All timestamps stored in UTC as ISO 8601 text (`2026-02-03T06:09:00+00:00`, with microseconds where the source has them); displayed in the HA instance's time zone, which the app reads from HA when it connects.

```sql
CREATE TABLE person (
  id          INTEGER PRIMARY KEY,
  name        TEXT NOT NULL UNIQUE,
  created_at  TEXT NOT NULL,
  archived    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE device (
  id            INTEGER PRIMARY KEY,
  kind          TEXT NOT NULL,          -- 'blood_pressure' | 'body_composition' | ...
  name          TEXT NOT NULL,
  ha_device_id  TEXT UNIQUE,            -- from the HA device registry
  config        TEXT NOT NULL,          -- JSON: metric -> entity_id mapping and the rest of the mapping result
  watched       INTEGER NOT NULL DEFAULT 1   -- 1 while the app collects from the device
);

CREATE TABLE measurement (
  id           INTEGER PRIMARY KEY,
  device_id    INTEGER NOT NULL REFERENCES device(id),
  kind         TEXT NOT NULL,           -- 'blood_pressure' | 'body_composition' | ...
  measured_at  TEXT NOT NULL,           -- device timestamp if the device has one, else HA state time
  person_id    INTEGER REFERENCES person(id),   -- NULL = unassigned
  assigned_at  TEXT,
  ingested_at  TEXT NOT NULL,
  source_key   TEXT NOT NULL,           -- dedupe key, see Ingestion
  UNIQUE (device_id, source_key)
);

CREATE TABLE value (
  measurement_id  INTEGER NOT NULL REFERENCES measurement(id) ON DELETE CASCADE,
  metric          TEXT NOT NULL,        -- 'systolic', 'diastolic', 'pulse', 'irregular_pulse', 'weight', ...
  num             REAL,                 -- numeric value; booleans stored as 0/1
  text            TEXT,                 -- for enum-like values, e.g. measurement_type = 'truread_average'
  unit            TEXT,                 -- as HA reports it: 'mmHg', 'bpm', 'kg', 'Ω', '°C'; NULL for flags
  PRIMARY KEY (measurement_id, metric)
);

CREATE TABLE ingest_cursor (
  device_id    INTEGER PRIMARY KEY REFERENCES device(id) ON DELETE CASCADE,
  source_key   TEXT NOT NULL,          -- source_key of the newest reading ingestion has seen
  primary_num  REAL                    -- its main value (the weight); NULL for the cuff
);

CREATE TABLE entity_override (
  entity_id     TEXT PRIMARY KEY,       -- a sensor the user set by hand
  ha_device_id  TEXT NOT NULL,          -- the HA device it belongs to
  metric        TEXT NOT NULL           -- a metric name, or 'ignore'
);

CREATE INDEX measurement_measured_at ON measurement(measured_at);
CREATE INDEX measurement_person ON measurement(person_id, measured_at);
CREATE INDEX entity_override_device ON entity_override(ha_device_id);

CREATE TABLE sync_link (                 -- a phone that fetches one person's measurements
  id            INTEGER PRIMARY KEY,
  person_id     INTEGER NOT NULL REFERENCES person(id) ON DELETE CASCADE,
  name          TEXT NOT NULL,          -- "Ana's iPhone"
  token_hash    TEXT NOT NULL UNIQUE,   -- SHA-256 of the phone's key; the key itself is not kept
  created_at    TEXT NOT NULL,
  since         TEXT,                   -- only measurements from this time on; NULL = all
  last_seen_at  TEXT
);

CREATE TABLE sync_delivery (             -- what a phone has acknowledged storing
  link_id         INTEGER NOT NULL REFERENCES sync_link(id) ON DELETE CASCADE,
  measurement_id  INTEGER NOT NULL REFERENCES measurement(id) ON DELETE CASCADE,
  sample          TEXT NOT NULL,        -- 'weight' | 'blood_pressure' | 'heart_rate'
  delivered_at    TEXT NOT NULL,
  PRIMARY KEY (link_id, measurement_id, sample)
);

CREATE INDEX sync_delivery_measurement ON sync_delivery(measurement_id);

CREATE TABLE setting (                   -- what the owner sets in the UI
  key    TEXT PRIMARY KEY,               -- 'sync_address': the address phones are given
  value  TEXT NOT NULL
);
```

`ingest_cursor` is the one table added to the first draft. HA keeps each sensor's current state, so the newest reading of every device is offered again on each catch-up. The cursor remembers that reading apart from `measurement`, for two reasons: a measurement the user deleted must not come back at the next restart, and a scale value that HA restored under a new `last_changed` must not be stored a second time (see [Ingestion](#ingestion)). It holds one row per device.

A kind names what is measured, not a brand, and `device.kind` uses the same words as `measurement.kind`. Version 0.1 stored `omron_bp` and `xiaomi_scale` there; migration 2 renames them. The `device` table is also the watch list: a row with `watched = 1` is collected from. A device the user stops watching keeps its row, with `watched = 0`, for as long as measurements refer to it, and is deleted otherwise.

`device.config` is written each time the app maps a device. Its keys: `metrics` (metric → entity_id), `ignored` (entity_id → reason), `related` (entities that are not ingested but hold health values in HA: derived sensors and the non-stabilized weight), `unmapped`, and `problems`.

Adding a new kind (glucose, …) means a new entry in `KINDS` and `KIND_METRICS`, mapping and grouping rules in `sources.py`, and a summary renderer in `present.py`, with no database schema change. The README lists the steps under "Adding devices and new kinds of source". Migrations are the `MIGRATIONS` list in `db.py`, applied in order and tracked with `PRAGMA user_version`. The schema is at version 4: version 1 is the first draft's schema plus `ingest_cursor`, version 2 adds `device.watched` and the generic kinds, version 3 adds `entity_override`, and version 4 adds `sync_link` and `sync_delivery`. A shipped migration is never edited; new ones are appended.

Metrics stored per kind:

| kind | metrics |
|---|---|
| `blood_pressure` | `systolic`, `diastolic`, `pulse`, `measurement_type` (text: `single` or `truread_average`), and every flag the cuff reports as 0/1: `irregular_pulse`, `body_movement`, `cuff_fit` (1 = the cuff was too loose), and on models that report them `improper_position` and `low_battery` |
| `body_composition` | `weight`, `impedance` (absent if not sent) |

A database written by version 0.3 or earlier can also hold `temperature` measurements. They are kept: the table shows any kind it has no renderer for by listing its stored values.

## Ingestion

The app subscribes to HA `state_changed` events over the WebSocket API and turns groups of entity changes into one `measurement`.

**Choosing devices.** The user picks the devices on the app's Devices page (see [UI](#ui)); nothing about them is typed. The first draft listed device IDs and kinds in the app's options. That was dropped after the first real install: the options form cannot list Home Assistant's devices, and the kind can be worked out from the device.

On every connection the app reads the device registry, the entity registry and all current states. From them it builds two things:

- **The device list.** For every device in the registry it detects the kind and publishes the result to the web UI: the device's name, maker and model, the device it hangs off if any, the detected kind or the reason it is unsupported, the mapping, and the device's sensors with what each reads now and what it is used for.
- **The plan.** For each watched device it stores the name, kind and mapping in the `device` row and starts a grouper. A watched device that has left the registry, or is no longer recognised, is not ingested, and the reason is shown on the Devices page.

**Detecting the kind.** The kinds in `KINDS` are tried in order: `blood_pressure`, then `body_composition`. For each, the device's entities are mapped to that kind's metrics. The first kind whose required metrics are all found, with no two entities competing for one metric, is the device's kind. The order makes a monitor that also reports a weight a monitor. A device that matches none is unsupported.

- Required metrics: `measured_at`, `systolic`, `diastolic` for blood pressure; `weight` for body composition.
- An entity is matched to a metric by its translation key first, then by a fragment of its unique ID, then by the end of its entity ID. The key tables are brand-specific (hass-omron, Xiaomi BLE); the entity-ID endings are not. A sensor with the `weight` device class is a weight, so other brands of scale are often detected without any setup.
- Not mapped: domains other than `sensor` and `binary_sensor`, entities disabled in HA, diagnostic and config entities, the sensors hass-omron derives, and the scale's non-stabilized weight. The last two are recorded as `related`, because they still hold health values in HA.
- A device with only a temperature sensor is unsupported. That also keeps room sensors and thermostats out of the list of devices to watch, where they would otherwise all qualify.

**Sensors set by hand.** The first draft had an options-level override, `entity_id → metric`, for cases the automatic mapping gets wrong. It is now made in the app: each device has a Sensors page that lists its sensors, and the user picks a metric, "Do not use" or "Automatic" for each from a menu (see [UI](#ui)). The choices are stored in `entity_override`. They win over the automatic mapping and take part in detection, so they can turn an unsupported device into a supported one. Only a device's own sensors can be set.

**Options.** The only option left is `log_level` (`debug`, `info`, `warning`, `error`).

**Changes while running.** Watching or unwatching a device, or saving a device's sensors, writes the database and asks ingestion for a resync: it reconnects, builds the list and the plan again, and catches up, without backoff. The same happens 5 s after an `entity_registry_updated` event for a watched entity or for any new entity, and when the user presses "Refresh list".

**Grouping rules per kind.** They live in `sources.py` and do no I/O: a grouper is fed state changes and the current time and returns finished readings.

- `blood_pressure`: the trigger is a change of the `measured_at` entity to a new valid timestamp. hass-omron updates all measurement sensors from one coordinator refresh, but HA delivers one event per entity and their order is not guaranteed, so the app waits a settle window of 2 s and then reads the latest state of every mapped entity and the `measurement_type` attribute. `measured_at` = the cuff's timestamp, converted to UTC. A reading whose systolic or diastolic has no value is skipped. If a second timestamp arrives inside the settle window, the first reading is emitted at once and a warning is logged; with one record per poll this does not happen.
- `body_composition`: the trigger is a change of the weight entity (for the Xiaomi scale, the stabilized weight). Open a window of 15 s; if the impedance entity changes inside the window, include it and close the window at once. A second weight inside the window closes the first reading without impedance. `measured_at` = the stabilized-weight state's `last_changed`. The non-stabilized weight entity is not mapped.

**Dedupe.** `source_key` is the device timestamp where one exists (Omron `measured_at`), otherwise the triggering entity's `last_changed`. The `UNIQUE (device_id, source_key)` constraint makes re-ingestion a no-op. On top of it, a reading is skipped when its `source_key` equals the device's `ingest_cursor`, which covers a measurement that was ingested and then deleted.

`unknown` and `unavailable` states are never ingested. A transition *out of* them is handled per kind, which differs from the first draft's "ignore":

- Cuff: stored like any other reading. After an HA restart the first real reading can arrive straight out of `unknown`, and the cuff's timestamp already prevents a duplicate.
- Scale: the reading is marked *uncertain*, because it may be an old value that HA restored under a new `last_changed`. An uncertain reading is skipped when its main value equals the one in the device's `ingest_cursor`, and stored otherwise.

**Catch-up on start.** After connecting, read the current state of each watched device and ingest it through the same rules (dedupe absorbs repeats). Scale readings from catch-up are always uncertain. For the scale, the impedance is included only when its `last_changed` is between 0.5 s and 15 s after the weight's; if the weight is less than 15 s old, the window stays open for the remaining time. This recovers the latest reading per device after an app or HA restart; older readings taken while the app was down are lost, which is accepted.

**Reconnect.** Reconnect to the WebSocket with backoff (1, 2, 5, 10, 30, then 60 s) and run catch-up again after each reconnect. The app pings HA every 30 s and reconnects when there is no answer. A rejected token is retried at the longest interval and reported on the Settings page.

**Logging.** The app logs that a reading arrived, for which device and when. It never logs measurement values or the access token. At `debug` level it logs each state change of a watched entity (the entity ID only), which shows the order and timing of a real reading.

**Known limits.**

- HA fires `state_changed` only when a state or its attributes differ. Two weighings in a row with exactly the same stabilized weight produce no second event and the second is not recorded. An impedance equal to the previous one is missed in the same way, so that weighing is stored without it.
- A scale reading taken while the app was down is treated as already known when its value equals the last one the app saw.
- **Verify** with the real cuff that 2 s is enough for all sensors to arrive, using the `debug` log.

## Removing the data from Home Assistant

Goal: HA keeps no history of these values; the app holds the only long-term copy.

1. **Recorder exclusion** (manual, documented in `health_inbox/DOCS.md`): add the watched entities to `recorder: exclude:` in `configuration.yaml`, then restart HA. HA stops writing their history and they drop out of the logbook and history views. The Settings page prints the exact YAML for the watched devices. The list holds the mapped entities and the `related` ones (derived sensors, non-stabilized weight), since those carry the same health values. Diagnostic entities are left out.
2. **Purge existing history:** the Settings page offers a "Purge HA history" action for the same list of entities. It removes both stores HA keeps: the state history, with `recorder.purge_entities` (`keep_days: 0`) through the REST API, and the statistics, with the WebSocket command `recorder/clear_statistics` for the sensors in the list. The first draft had only the history purge. That turned out not to meet the goal: HA keeps long-term statistics (an hourly minimum, mean and maximum per sensor) apart from the state history, a history purge does not touch them, HA never deletes them by itself, and the History view falls back to them once the state history is gone. Statistics are cleared first, because HA waits only 10 s for its recorder and the history purge would keep it busy. The result says how many sensors had statistics before and whether any are left; a failure of either part is reported. A confirmation page names the HA instance, from the configured URL, and the entities, and the request needs a ticked confirmation box.
3. **What remains in HA, by design:** each sensor's current state while HA runs, which HA restores after a restart. That is one value per sensor, not a history, and the integrations need it.
4. hass-omron's measurement sensors restore their last value after an HA restart from HA's restore-state store, which does not depend on the recorder. So after a restart catch-up sees the previous reading again and the cuff's timestamp dedupes it. **Verify** this on the real system with the entities excluded from the recorder. If the sensors show `unknown` instead, that is harmless too: catch-up ignores unknown states, and the next reading is stored.

The latency-probe automation used during setup should be removed from HA; it is not needed.

## UI

Server-rendered pages under ingress. Every page sits at the top level of the app (`./`, `measurement`, `people`, `phones`, `pair`, `devices`, `device`, `settings`, `purge`, `export.csv`, `health.db`, `static/…`), and all links, form actions and redirects are relative, so they work behind the ingress path prefix. Changes are made with POST and answered with a redirect back to the page, carrying a one-line result message.

**Measurements (main page).** One table, one row per measurement, newest first.

- Columns: checkbox, measured at (local time), kind, device, summary, person (a menu showing the person or "Unassigned").
- Summary is rendered per kind, e.g. `128/82 mmHg · pulse 64 · TruRead · irregular pulse`, `72.4 kg · impedance 498 Ω`. Flags appear only when set; a set cuff-fit flag reads "cuff too loose".
- Filters: person (including **Unassigned**, the default view, and **Everyone**), kind, date range in local days. Filters live in the query string (`person`, `kind`, `from`, `to`, `page`) so a filtered view can be bookmarked.
- Bulk assign: select rows, pick a person, apply. Also per-row assign, reassign, and unassign through the menu in the row.
- Row detail (separate page, reached from the measurement's time): every stored value with its unit, the derived figures computed on the fly (labelled as derived), assignment and ingestion time, the phones it was sent to, and a delete action with a confirmation step. Derived figures for blood pressure: pulse pressure, estimated mean arterial pressure, and the category of the ESH 2023 office classification. The other kinds have none: BMI and body-fat estimates would need a height the app does not hold.
- Pagination: 200 rows per page, with newer and older links.
- A link under the table downloads the current filtered view as CSV.

**People.** List, create, rename, archive, restore. Archived people disappear from the assign menus but keep their measurements and stay available as a filter. Hard delete is allowed only for a person with no measurements. Each person has a Phones page, reached from a count in the list: the phones connected for them, with when each last fetched and how many measurements it stored, a "Disconnect" button, and a form to connect another. Connecting leads to the pairing page (see [Phone sync](#phone-sync)).

**Phones.** A tab of its own since 0.5.1, because the count on the People page was the only way to the pairing page and the owner did not find it. It lists every connected phone, grouped by person, with the same columns and "Disconnect", and has the form to connect one: a menu of the people who are not archived, an optional name (a phone without one is called "<person>'s iPhone"), and the history tick box. With no people yet it points to the People page. Actions taken on the tab return to the tab.

**Devices.** Where the user chooses what to collect from.

- Watched devices, each with its type, HA device ID, last ingestion time, measurement count, the entity found for every metric, the entities that were not ingested and why, and a "Stop watching" button. Stopping keeps the measurements.
- Devices no longer watched that still have measurements, with "Watch again".
- Every device in Home Assistant, as of the last connection. Supported ones come first, by kind and name, with their detected type and a "Watch" button, or "Watched". Unsupported ones are folded away under a count and labelled "Unsupported" with the reason; trying to watch one answers that it is not supported. A filter by name, maker or model, kept in the query string, and a "Refresh list" button.
- Every device, supported or not, links to its Sensors page: a table of the device's sensors with the name, the entity ID, the current reading, what the mapping uses it for or why it is not used, and a menu to set it by hand. The menu offers "Automatic", "Do not use" and every metric, grouped by kind. Saving answers with what the device is now read as, or why it is still unsupported. Two sensors cannot be set to the same metric.
- No setup step asks for a typed device ID, entity ID or kind.

**Settings.** Connection status to HA with the last error, HA version and time zone, the number of watched devices, the recorder exclusion list, the "Purge HA history" action, and export: a download of `health.db` (a consistent snapshot) and a CSV of all measurements.

**CSV.** One row per measurement: id, time in UTC and local time, kind, device, person, then one column per stored metric with a `_unit` column beside it where the metric has a unit. Derived figures are not exported.

**Safeguards.** Pages and exports are sent with `Cache-Control: no-store`. POST requests that a browser marks as cross-site are refused. Authentication stays with HA ingress.

## Phone sync

Goal: a person's measurements also end up in the health app on their phone. Version 0.5.0 does this for Apple Health.

**Why a shortcut.** Apple Health can only be written from the phone itself; there is no server API. The owner asked for something lighter than a full app. App Clips cannot read or write Health data and are part of a published app anyway; widgets and settings pages belong to an installed app; a web page has no access. Apple's Shortcuts app is preinstalled and has a "Log Health Sample" action, so a shortcut on the phone does the writing and the app only has to offer the data. A native app remains the only way to get what a shortcut cannot do (see [Later](#later-not-part-of-this-build)).

**The door.** The web UI sits behind HA's login, which a shortcut cannot pass. So the app has a second listener, on port 8098, reachable on the home network:

```
GET /s/<key>                              what this phone has not stored yet
GET /s/<key>/ack/<measurement>/<sample>   "stored" (POST is accepted too)
```

The listing is JSON with the person's name, the phone's name, and three lists, one per kind of Health sample: `weight` (value in kg), `blood_pressure` (systolic, diastolic) and `heart_rate` (the pulse of a blood pressure reading). Every entry has a `date` in the HA time zone with its offset, and an `ack` address to call once the sample is stored. The lists are separate, and each entry carries its own ready-made `ack` address, so the shortcut is three identical loops with nothing to compute.

The first address is also what the pairing code holds. A browser that opens it gets a page with an "Add the shortcut" link, a "Connect this phone" button and no measurements, and that visit is not counted as a fetch. A browser is a client that asks for `text/html` and whose `User-Agent` starts with `Mozilla/`; the shortcut does neither, and anything short of both gets the JSON.

- A phone is offered the measurements assigned to its person, oldest first, from the link's `since` on, minus the samples it has acknowledged. At most 200 samples per answer; `more` says when the rest follows on the next run.
- Delivery is at least once per sample. A run that is cut off resumes without repeating what was acknowledged. A sample is repeated only if the phone stored it and the acknowledgement did not arrive.
- A phone can acknowledge only its own person's measurements.
- Weights reported in g, lb or st are converted to kg. A blood pressure not in mmHg is not sent. Impedance and the cuff's flags have no counterpart in Apple Health and are not sent.

**Pairing without copying a key.** The owner's concern was having to paste a key into the automation. Instead:

1. On a person's Phones page, "Connect" creates a link and a key (32 random bytes). Only the key's SHA-256 is stored, since the database is in backups and can be downloaded.
2. The pairing page shows a QR code that holds the phone's address, `http://<host>:<port>/s/<key>`, and nothing else. Scanned with the Camera it opens a page for the phone, described in step 4; scanned by the shortcut it is kept, as in step 3.
3. The shortcut personalizes itself when it runs. With no address kept yet, it opens the camera with its "Scan QR or Barcode" action, the user points it at the page, and the shortcut keeps the address in its own Storage. Storage came with iOS 27; it holds a value inside a shortcut between runs, so no file is involved. Later runs, also from an automation, read the kept address.
4. Two side doors lead to the same result. A phone that shows the pairing page cannot scan it, so the page has a "Connect this phone" button with the link `shortcuts://run-shortcut?name=Health%20Inbox&input=text&text=<address>`, which runs the shortcut with the address as its input; the shortcut keeps an input it is given. And a user who scans the code with the Camera opens the address in a browser, which is answered with a small page that offers the shortcut itself and then the same button (see "The door"). For a phone without the shortcut this is the way in.

The owner would have preferred a download with the key already inside. That cannot be done: a shortcut file must be signed by Apple, an iCloud share link is the same for everyone, and nothing can be passed in on import. The owner also did not want the key in a file on the phone, which is what Storage avoids. The address could have been fixed in the shortcut, as it is the same for the household; it travels in the code instead, so that the shortcut holds nothing of one household and a changed address needs a new scan, not an edit.

The shortcut as built holds no address and no key, so one copy can be shared with the whole household. It should be shared before its first run: whether a stored value travels with a shared shortcut is not documented. The key can be shown only on that page, for 15 minutes after connecting, from memory; afterwards the phone has to be disconnected and connected again. The page says how many minutes the code stays valid.

By default the address is plain HTTP on the sync port, at the host the browser uses to reach Home Assistant, since that address is known to work on this network. The server reads it from `X-Forwarded-Host`, which ingress passes on, or from `Host`. Because a proxy in front of Home Assistant can hide it, the page's script compares that with `window.location.hostname` and, if they differ, reloads the page once with the window's host in a `browser` parameter, which then wins. The script lives in `static/app.js`, as the content security policy allows no inline script. A browser's host is used only if it is on the home network: a private, loopback, link-local or carrier-grade NAT address, a name without a dot, or a name ending in `.local`, `.lan`, `.home`, `.home.arpa`, `.internal`, `.localdomain` or `.fritz.box`, and never the Supervisor's own network (`172.30.32.0/23`). The sync port is not reachable from anywhere else, so when the page was opened from the internet the host is that of HA's `internal_url`, and failing that `homeassistant.local`. The page shows the address and says where it came from.

A folded "Change the address" form saves an address of the owner's choosing in the `setting` table, as `sync_address`. A saved address wins over the default, for this code and for every phone connected later, and an empty one returns to the default. It is the way to https: the owner asked for an `https://` address, and reaches Home Assistant through a reverse proxy on a Synology NAS with a Let's Encrypt certificate. The app does not serve TLS itself, because it cannot make a certificate that phones trust. Instead the owner adds a proxy entry that forwards to the sync port and saves the proxy's address, for example `https://ha.example.com:8098`. What is accepted: `https://name[:port]`, `http://name[:port]`, or a bare host, which means plain HTTP on the sync port; no path, query or user. A phone connected earlier keeps the address it scanned.

**Security posture.** The key in the path is the only credential. It names one phone of one person, allows the two calls above and nothing else, and is revoked by "Disconnect". Unknown keys and unknown paths get the same 404. The sync listener serves no page of the UI, only the one page for a browser that opens a phone's address, and the UI port serves no sync call. The key is never logged. The port itself speaks plain HTTP, so on a direct connection someone able to listen on the home network could read values in transit; the port must not be forwarded from the internet. With a reverse proxy in front, the stretch from the phone to the proxy is encrypted and the one from the proxy to the app is not. The links in an answer must lead back the way the phone came, so the listing and the browser page take the scheme from `X-Forwarded-Proto` and the host from `X-Forwarded-Host`, falling back to `Host`. A proxy that does not send the scheme is covered by the saved address: a request for the host of a saved `https://` address is answered with https links. These headers only shape links returned to the caller, who already holds the key. A proxy that is reachable from the internet makes the sync address reachable too; restricting it to the home network is the owner's to do in the proxy, and the documentation says so.

**What a shortcut cannot do.** It can add samples but not change or delete them, and it cannot attach an identifier to them. So reassigning or deleting a measurement that a phone already stored cannot be propagated. The app says so when that happens and names the phone, and the measurement's page shows where it was sent.

**The shortcut.** Its step-by-step recipe is in `health_inbox/DOCS.md`: keep the input if there is one, read the kept address, scan and keep it if there is none, fetch, drop the address and stop if the answer is the 404 of an unknown key, then for each of the three lists log a Health sample per entry and call its `ack`. Dropping the address on that 404 makes a disconnected phone ask for a new code on its next run. It needs iOS 27 for Storage; on older versions a file in the Shortcuts folder takes Storage's place. The owner confirmed the three Storage actions and their names on iOS 27 ("Store Content", "Get Stored Content", "Delete Stored Content", each with a "Global Value" switch, which stays off so that the value belongs to this shortcut alone).

The shortcut is handed out ready made. The owner had it generated on iOS 27 by describing the recipe to Siri in the Shortcuts app, and shared it; the description is kept in `DOCS.md`. Apple signs and hosts a shared shortcut, so its iCloud link is the one thing a phone needs to add it, with no Mac and nothing to build. The app holds that link as `SHORTCUT_LINK` in `sync.py` and offers it in two places: next to the code on the pairing page, for a phone that shows that page, and first on the page a phone's browser gets after scanning the code with the Camera. That makes the Camera the main path: scan, "Add the shortcut", back, "Connect this phone". A phone that has the shortcut can still run it and let it scan.

`shortcut/Health Inbox.unsigned.shortcut` is a readable copy of what the link serves, the 29 actions as a property list, read from iCloud's record of the shared shortcut. It differs from the hand recipe in form, not in effect: it keeps the address in a variable, and reads keys of the JSON answer directly where the recipe uses "Get Dictionary Value". The file holds no address and no key. `shortcut/README.md` says how to replace it, and how to sign a copy on a Mac should the link ever be gone.

**Verify** on a real iPhone; it could not be built or run where the app was developed. The owner has since run it on iOS 27 against the real app, through an https address on a reverse proxy: the link adds the shortcut, "Connect this phone" runs it, and weights, heart rates and the diastolic value arrived right. The systolic value arrived as 1: the generated shortcut gave it the unit `Pa`. The owner set it to mmHg and shared the shortcut again; 0.5.2 hands out that one, and the test requires mmHg for both values. With that shortcut the owner confirmed that the values in Apple Health are correct, and that a personal automation runs it without asking for anything after the first use.

**Android.** Not covered. Health Connect accepts data only from an installed app, and Google's Instant Apps, the counterpart of App Clips, were discontinued at the end of 2025.

## Development

Development happens on the owner's machine (Apple Silicon Mac). The code must not assume it runs under the Supervisor.

- **Configurable HA connection.** Two settings, read from environment variables: `HA_URL` and `HA_TOKEN`. Under the Supervisor they default to `http://supervisor/core` and `SUPERVISOR_TOKEN`, and the WebSocket URL is derived from the base URL as `<HA_URL>/api/websocket`. Locally they point at the real HA (`http://homeassistant.local:8123`) with a long-lived access token, or at the fake HA server. No other code path may differ between the two modes.
- **Other settings**, also environment variables: `DB_PATH` (default `/data/health.db`), `OPTIONS_PATH` (default `/data/options.json`), `HOST` and `PORT` (default `0.0.0.0` and `8099`), `ALLOWED_CLIENTS` (comma-separated client addresses; empty means anyone; `run.sh` defaults it to the ingress address), `LOG_LEVEL` (overrides the option), and for phone sync `SYNC_PORT` (default `8098`; `0` turns it off) and `SYNC_HOST` (default: the same as `HOST`).
- **Local run.** `make run` starts the app as a plain Python process, serving the UI at `http://localhost:8099`. Relative links (see [UI](#ui)) make the same pages work behind ingress. Local databases and options live in the repo's ignored `.local/` folder. `make image` builds the container and `make run-image` runs it against the fake.
- **Fake HA by default.** `make fake-ha` starts the fake HA server from [Testing](#testing) on port 8123. It replays the scenarios in `tests/fixtures/scenarios` for the cuff and the scale in a loop, with fresh timestamps and invented values, and `make run` connects to it with its own database, `.local/fake.db`. The fake's cuff and scale are then watched from the Devices page; its thermometer and plug are listed as unsupported. This is the default for daily work and for the coding agent. Connect to the real HA only to check behaviour against live devices.
- **Fake phone.** `tests/fake_phone.py` does what the shortcut does: it fetches, keeps the samples in place of Apple Health, and acknowledges each. Given the address in the pairing code, it runs against the app from the command line, so phone sync can be tried without a phone.
- **Real HA.** `make run-real` reads `HA_URL` and `HA_TOKEN` from `.env` and writes to `.local/health.db`. Devices are chosen on the Devices page.
- **Secrets.** The long-lived token is full access to the owner's Home Assistant. Keep it in `.env`, which is listed in `.gitignore`. Never commit it, log it, print it in errors, or include it in fixtures. A coding agent must not ask for the token or read `.env`. It works against the fake server, and the owner runs anything that needs the real HA.
- **Real data.** A dev database filled from the real HA holds real health readings. It lives in `.local/`, never in fixtures or test data. Fixtures use invented values. The "Purge HA history" action acts on the real recorder, so it shows which HA instance it is about to act on, from the configured URL, before running.
- **Supervisor check.** Before milestone 1 is considered done, install the app once in Home Assistant's app devcontainer, or from the local `/local_apps` folder on the real HA. That run verifies the `config.yaml` options schema, ingress and the container build. Done on the real HA: the manifest and options form (0.1.0), updates through the repository, and the pages behind ingress (0.3.0).

## Testing

`make test` (or `python3 -m unittest` in `health_inbox/`) runs everything with the standard library's `unittest`. Do not add a test-only dependency without approval.

- **Grouping rules** (`test_sources.py`), fed with the state-change sequences in `tests/fixtures/sequences`: a single cuff reading in either event order, duplicate `measured_at`, unavailable/unknown transitions, missing values, impedance inside the window, after the window and never arriving, two people back to back, and catch-up after a restart and in the middle of a weighing. Each file carries its expected readings. The same module tests the entity mapping and the kind detection against the fake registry.
- **Database** (`test_db.py`): migrations from empty and from version 1, the dedupe constraint, the ingest cursor, watching and unwatching, sensors set by hand, people rules, assignment and filters, and settings.
- **QR codes** (`test_qr.py`): fingerprints of codes that were decoded by two independent decoders, capacities from the standard, the fixed patterns, and the standard's worked Reed-Solomon example.
- **Phone sync** (`test_sync.py`): what a phone is offered and may acknowledge, isolation between people, links with and without history, unit handling, catching up in portions, revocation, the key never being stored or logged, and the same calls over HTTP made by the fake phone, including an interrupted run.
- **WebSocket** (`test_ws.py`): the client against the module's own server, including large messages, fragments, pings and lost connections.
- **End-to-end ingestion** (`test_ingest.py`) against the fake HA: catch-up, a live cuff reading, reconnect without duplicates, a deleted measurement staying deleted, the scale with and without impedance, a restored scale value after an HA restart, a thermometer staying uncollected, a rejected token, sensors set by hand, a registry change, the published device list with each device's sensors, and a device watched and unwatched while running.
- **Shortcut** (`test_shortcut.py`): the shortcut file in the repository is run against the app by `shortcut_runner.py`, which follows its actions step by step, makes the requests for real, and stands in only for the camera, the shortcut's Storage and Apple Health. Covered: the first run scans, keeps the code and stores every sample once; later runs neither scan nor repeat; the "Connect this phone" input is kept; a disconnected phone drops its code, stops, and scans again when reconnected; a run that is cut off resumes; the result equals what the scripted phone stores. An action the runner does not know fails the run. Also that the file is sound and holds no address.
- **Web UI** (`test_web.py`): every page and action through the request handler, the Devices page with supported, unsupported and filtered devices, the Sensors page and its saving rules, the Phones and pairing pages, relative links only, HTML escaping, the CSV and database exports, and the purge against the fake HA, covering both the history and the statistics.

The fake HA (`tests/fake_ha.py`) is written with the standard library and `app/ws.py`. It serves authentication, `subscribe_events`, `get_states`, `get_config`, the registry lists, `ping`, reading and clearing recorder statistics, and `POST /api/services/…`, and writes states the way HA does: a repeated identical state fires no event.

**The fixtures are not recordings.** The registry, states, scenarios and sequences were written by hand from the source of hass-omron and the core Xiaomi BLE integration, with invented values. Sequences captured from the real devices would be better evidence; any such capture must have its values replaced before it becomes a fixture.

## Build order and status

The seven steps of the first draft were implemented in version 0.1.0. Steps 8 to 11 came out of the first real install and are in versions 0.2.0 to 0.4.1. Step 12 starts the phone side and is in version 0.5.0.

1. **Skeleton:** app manifest, container, ingress page in the HA sidebar.
2. **Database and people:** schema, migrations, people CRUD page.
3. **Omron ingestion:** WebSocket subscription, registry mapping, grouping, dedupe, catch-up; measurements visible in the table.
4. **Assignment:** filters, per-row and bulk assign, unassign, delete.
5. **HA cleanup:** documentation for recorder exclusion, "Purge HA history" action.
6. **Xiaomi scale** grouping, and **temperature** (removed again in step 10).
7. **Export:** database download and CSV.
8. **Device picker:** the Devices page, kind detection, generic kinds, and the watch list in the database instead of the options.
9. **Sensors by hand:** a Sensors page per device with a menu per sensor, replacing the last free-text option.
10. **Temperature removed:** the kind, its grouping rule and its fixtures. Stored temperature measurements are kept.
11. **Statistics purged too:** "Purge HA history" also clears HA's long-term statistics (0.4.1).
12. **Phone sync for Apple Health:** a sync port, phone links paired by a QR code, and a shortcut recipe (0.5.0); a Phones tab (0.5.1); the shortcut with the right blood pressure unit (0.5.2).

Milestone 1 is done when a real cuff measurement appears in the table within a few seconds of its arrival in HA, can be assigned to a person, and the table filters by that person. **It is done:** the owner reported from the real system (version 0.4.0) that everything works, with one doubt, the purge, because old values were still visible as long-term statistics. Version 0.4.1 clears those too. Nothing in this build is left unconfirmed on the real system.

Confirmed by the owner on version 0.5.2:

- With the entities excluded from the recorder and HA restarted, new readings of the cuff and of the scale arrive in the app. hass-omron (checked at 4.9.0) does not use the recorder at all; it keeps its last values in HA's restore-state store. A pause the owner first put down to the exclusion was a stuck Bluetooth proxy: while the proxy does not answer, HA hears neither device and the app receives nothing, with no error on either side.
- Phone sync end to end: HA publishes port 8098, a reverse proxy with a certificate in front of it serves an https address, the phone adds the shortcut from its link and connects, and weights, blood pressures and heart rates arrive in Apple Health with the right values.
- A personal automation runs the shortcut without asking for anything after the first use.
- "Purge HA history" removes the long-term statistics from the real recorder as well as the state history.

## Later (not part of this build)

Recorded here so the data model is not designed against them:

- A native phone app. Apple Health is served by a shortcut since 0.5.0 (see [Phone sync](#phone-sync)), which cannot change or delete what it stored. A native app with HealthKit could use the measurement ID as the sync identifier so reassignments and deletions propagate, and could sync in the background. Android Health Connect, and Samsung Health through it, need an installed app in any case.
- Starting a phone's sync when a measurement is assigned to its person, where it now waits for the phone's automation. The owner wants to think about this later. Two leads found along the way, neither tried: Home Assistant's Companion app can show a notification that runs a named shortcut when tapped, and iOS 27 has a personal automation that runs when a notification arrives from a chosen app.
- Assignment from a push notification ("who measured?") instead of the web UI.
- Suggesting a person for scale readings based on recent weights.
- Deciding whether measurements are deleted from the app once synced to the phones.
- Encryption at rest.
