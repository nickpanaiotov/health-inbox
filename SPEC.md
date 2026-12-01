# Health Inbox — project context and spec

This file is the working context for building **Health Inbox**, a Home Assistant app (formerly "add-on") that takes health measurements out of Home Assistant, stores them in its own SQLite database, and lets a person assign each measurement to a household member through a web UI.

Read the whole file before writing code. Sections marked **Verify** are assumptions to confirm against the running system or current Home Assistant docs before relying on them.

## Ground rules

- **Dependencies.** Keep third-party dependencies to a minimum. Prefer the Python standard library and what the Home Assistant base image already ships. **Do not add any third-party dependency (Python package, JS library, CSS framework, base image change) without explicit approval from the owner.** When one seems necessary, stop, explain why the standard library is not enough, name the package and version, and wait for a yes. The proposed baseline in [Stack](#stack) also needs approval before first use.
- **One copy of the data.** The app is the system of record. Home Assistant is only the ingestion path; the app's job includes making sure HA does not keep a history of these values (see [Removing the data from Home Assistant](#removing-the-data-from-home-assistant)).
- **Store what the device measured, nothing derived.** Derived figures (mean arterial pressure, pulse pressure, BP category, BMI, body fat estimates) are computed at display time, never stored.
- **Out of scope for now:** encryption at rest, phone apps, Apple Health / Health Connect / Samsung Health sync, charts, authentication beyond what HA ingress provides, multi-household. Do not build hooks for these speculatively; keep the data model clean enough that they can be added later.

## Background: the hardware already in place

| Source | Device | How it reaches HA |
|---|---|---|
| Blood pressure | Omron Evolv, model code **HEM-7600T-E** (European HEM-7600T) | [hass-omron](https://github.com/eigger/hass-omron) custom integration, over an ESPHome Bluetooth proxy (ESP32-WROOM-32). Example entity: `sensor.hem_7600t_e_21e8_measured_at`. |
| Weight / body composition | Xiaomi Mi Body Composition Scale, model **XMTZC02HM** | Core HA **Xiaomi BLE** integration (passive advertisements, same proxy). |
| Temperature | Not chosen yet | Will be a generic single-value HA sensor. |

Facts about these sources that matter for ingestion:

- **Omron cuff.** The cuff is read by polling (5-minute scheduled poll plus a "fast read" HA automation triggered when the cuff starts advertising; that automation stays in HA and is not this app's concern). Each successful read updates a group of sensors together: systolic, diastolic, pulse, a measurement timestamp (`…_measured_at`, the cuff's own clock, kept in sync by hass-omron), measurement type (single / TruRead average, exposed as an attribute), and flag binary sensors (irregular pulse, body movement, cuff fit, and possibly others). hass-omron also exposes derived sensors (pulse pressure, estimated MAP, BP category) and diagnostics (duration, last failure, last readout, connection). **Ignore derived and diagnostic entities.** Each poll delivers only the newest record, so two measurements taken back to back can lose the first one; this is a known limit, not something the app can fix.
- **Xiaomi scale.** No device timestamp. A weighing produces a non-stabilized mass (ignore), a stabilized mass, and, only if the person stays on the scale until the display turns off, an impedance value a few seconds later. The scale does not know who is standing on it.
- **Entity names.** Only `sensor.hem_7600t_e_21e8_measured_at` is confirmed. **Verify** the other entity IDs from the HA device pages; do not hard-code guesses. The app should resolve entities from the HA device registry where possible.

## Packaging

A Home Assistant app in its own Git repository, installable as a custom app repository (or from the local `/addons` folder during development).

- One container holds the backend, the server-rendered frontend, and the SQLite database.
- Database at `/data/health.db`. `/data` is persistent and is included in HA backups (that copy is intended).
- UI served through **ingress**, with a sidebar panel (icon `mdi:heart-pulse`, title "Health"). Ingress means HA handles login; the app trusts ingress and listens only on the ingress port.
- `homeassistant_api: true` so the app can use the HA WebSocket and REST APIs with the Supervisor-provided `SUPERVISOR_TOKEN`.
- Target architectures: at least `aarch64` and `amd64`.

**Verify** the current app `config.yaml` schema, ingress headers, base-image names, and the Supervisor API endpoints (`ws://supervisor/core/websocket`, `http://supervisor/core/api/…`) against the current developer docs before writing them.

Suggested repository layout:

```
repository.yaml
health_inbox/
  config.yaml          # app manifest: ingress, homeassistant_api, options schema
  Dockerfile
  run.sh               # or s6 service definition, whichever the base image expects
  app/
    __main__.py        # starts web server + ingestion task
    db.py              # schema, migrations, queries
    ingest.py          # HA WebSocket subscription, grouping, dedupe, catch-up
    sources.py         # per-kind grouping rules (omron_bp, xiaomi_scale, temperature)
    web.py             # routes
    templates/         # server-rendered HTML
    static/            # CSS, vendored JS (if approved)
  tests/
```

## Stack

Python 3 in the HA Python base image. Proposed baseline, **each item needs approval before use**:

- **aiohttp** — a single package that provides both the HTTP server for the UI and the WebSocket client for the HA API. Without it, the standard library has no WebSocket client.
- **Jinja2** — HTML templates. Alternative with no dependency: `string.Template` plus small helpers.
- **htmx** (one vendored JS file, no build step) — partial page updates for filtering and assigning. Alternative with no dependency: plain HTML forms with full page reloads.

`sqlite3` from the standard library for the database. No ORM. No frontend build toolchain.

## Data model

All timestamps stored in UTC as ISO 8601 text; displayed in the HA instance's time zone.

```sql
CREATE TABLE person (
  id          INTEGER PRIMARY KEY,
  name        TEXT NOT NULL UNIQUE,
  created_at  TEXT NOT NULL,
  archived    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE device (
  id            INTEGER PRIMARY KEY,
  kind          TEXT NOT NULL,          -- 'omron_bp' | 'xiaomi_scale' | 'temperature' | ...
  name          TEXT NOT NULL,
  ha_device_id  TEXT UNIQUE,            -- from the HA device registry
  config        TEXT NOT NULL           -- JSON: metric -> entity_id mapping, kind-specific settings
);

CREATE TABLE measurement (
  id           INTEGER PRIMARY KEY,
  device_id    INTEGER NOT NULL REFERENCES device(id),
  kind         TEXT NOT NULL,           -- 'blood_pressure' | 'body_composition' | 'temperature' | ...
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
  unit            TEXT,                 -- 'mmHg', 'bpm', 'kg', 'ohm', '°C'; NULL for flags
  PRIMARY KEY (measurement_id, metric)
);
```

Adding a new kind (temperature, glucose, …) means a new `kind`, a grouping rule in `sources.py`, and a summary renderer, with no schema change. Use a simple versioned migration table from the first commit (`PRAGMA user_version` is enough).

Metrics stored per kind:

| kind | metrics |
|---|---|
| `blood_pressure` | `systolic`, `diastolic`, `pulse`, `measurement_type` (text), and every flag the cuff reports (`irregular_pulse`, `body_movement`, `cuff_fit`, …) as 0/1 |
| `body_composition` | `weight`, `impedance` (absent if not sent) |
| `temperature` | `temperature` |

## Ingestion

The app subscribes to HA state changes over the WebSocket API and turns groups of entity changes into one `measurement`.

**Configuration.** The app's options list the HA devices to watch, by HA device ID, each with a `kind`. On start, the app reads the device and entity registries, maps each relevant entity to a metric by its translation key or unique ID suffix, stores the mapping in `device.config`, and logs anything it could not map. An options-level override (`entity_id → metric`) handles cases the auto-mapping gets wrong.

**Grouping rules per kind.**

- `omron_bp`: the trigger is a change of the `measured_at` entity to a new valid timestamp. On trigger, read the current state of all mapped metric entities and the measurement-type attribute, and create one measurement with `measured_at` = the cuff's timestamp. **Verify** that hass-omron updates all values in the same coordinator update as `measured_at`; if not, wait a short settle window (≈2 s) before reading.
- `xiaomi_scale`: the trigger is a change of the stabilized-mass entity. Open a window of 15 s; if the impedance entity changes inside the window, include it. `measured_at` = the stabilized-mass state's `last_changed`. Ignore the non-stabilized mass entity.
- `temperature`: every state change to a valid number is one measurement; `measured_at` = `last_changed`.

**Dedupe.** `source_key` is the device timestamp where one exists (Omron `measured_at`), otherwise the triggering entity's `last_changed`. The `UNIQUE (device_id, source_key)` constraint makes re-ingestion a no-op. Ignore `unknown` / `unavailable` states and transitions out of them.

**Catch-up on start.** After connecting, read the current state of each watched device and ingest it through the same rules (dedupe absorbs repeats). This recovers the latest reading per device after an app or HA restart; older readings taken while the app was down are lost, which is accepted.

**Reconnect.** Reconnect to the WebSocket with backoff; run catch-up again after each reconnect.

## Removing the data from Home Assistant

Goal: HA keeps no history of these values; the app holds the only long-term copy.

1. **Recorder exclusion** (manual, documented in the app's README): add the watched entities to `recorder: exclude:` in `configuration.yaml`, then restart HA. HA stops writing their history and they drop out of the logbook and history views.
2. **Purge existing history:** the app UI offers a "Purge HA history" action that calls `recorder.purge_entities` for all watched entities (`keep_days: 0`). Show it on the settings page with a confirmation step.
3. **What remains in HA, by design:** each sensor's current state while HA runs, which HA restores after a restart. That is one value per sensor, not a history, and the integrations need it.
4. **Verify** how hass-omron behaves after an HA restart with its entities excluded from the recorder (its sensors may show unknown until the next reading). That is harmless for this app because catch-up ignores unknown states.

The latency-probe automation used during setup should be removed from HA; it is not needed.

## UI

Server-rendered pages under ingress. All links and form actions must be relative so they work behind the ingress path prefix.

**Measurements (main page).** One table, one row per measurement, newest first.

- Columns: checkbox, measured at (local time), kind, device, summary, person (or "Unassigned").
- Summary is rendered per kind, e.g. `128/82 mmHg · pulse 64 · TruRead · irregular pulse`, `72.4 kg · impedance 498 Ω`, `36.8 °C`. Flags appear only when set.
- Filters: person (including **Unassigned**, the default view), kind, date range. Filters live in the query string so a filtered view can be bookmarked.
- Bulk assign: select rows, pick a person, apply. Also per-row assign, reassign, and unassign.
- Row detail (expand or separate page): every stored value with its unit, the derived figures computed on the fly (labelled as derived), ingestion time, and a delete action with confirmation.
- Pagination or "load more" once the table passes a few hundred rows.

**People.** List, create, rename, archive. Archived people disappear from the assign menus but keep their measurements and stay available as a filter. Hard delete is allowed only for a person with no measurements.

**Settings.** Watched devices and their resolved entity mapping (read-only, from options), connection status to HA, last ingestion time per device, the "Purge HA history" action, and a database export (download of `health.db` or a CSV of the current filtered view).

## Development

Development happens on the owner's machine (Apple Silicon Mac). The code must not assume it runs under the Supervisor.

- **Configurable HA connection.** Two settings, read from environment variables: `HA_URL` and `HA_TOKEN`. Under the Supervisor they default to `http://supervisor/core` and `SUPERVISOR_TOKEN`, and the WebSocket URL is derived from the base URL. Locally they point at the real HA (`http://homeassistant.local:8123`) with a long-lived access token, or at the fake HA server. No other code path may differ between the two modes.
- **Local run.** The app runs as a plain Python process or as its own container, serving the UI at `http://localhost:8099`. Relative links (see [UI](#ui)) make the same pages work behind ingress. `DB_PATH` is configurable, defaulting to `/data/health.db`. Locally it points somewhere inside the repo's ignored `.local/` folder.
- **Fake HA by default.** The fake HA WebSocket server from [Testing](#testing) also runs as a dev target, replaying recorded state-change sequences for the cuff, scale and temperature. This is the default for daily work and for the coding agent. Connect to the real HA only to check behaviour against live devices.
- **Secrets.** The long-lived token is full access to the owner's Home Assistant. Keep it in `.env`, which is listed in `.gitignore`. Never commit it, log it, print it in errors, or include it in fixtures. A coding agent must not ask for the token or read `.env`. It works against the fake server, and the owner runs anything that needs the real HA.
- **Real data.** A dev database filled from the real HA holds real health readings. It lives in `.local/`, never in fixtures or test data. Fixtures use invented values. The "Purge HA history" action acts on the real recorder, so it must show which HA instance it is about to act on, from the configured URL, before running.
- **Supervisor check.** Before milestone 1 is considered done, install the app once in Home Assistant's app devcontainer, or from the local `/addons` folder on the real HA. That run verifies the `config.yaml` options schema, ingress and the container build.

## Testing

- Unit tests for the grouping rules, fed with recorded state-change sequences (including impedance arriving late, impedance never arriving, duplicate `measured_at`, unavailable/unknown transitions).
- A database test that runs migrations from empty and checks the dedupe constraint.
- A small fake HA WebSocket server for an end-to-end ingestion test, written with the standard library or with the approved WebSocket package. Do not add a test-only dependency without approval.

## Build order

1. **Skeleton:** app manifest, container, ingress page showing "hello" in the HA sidebar.
2. **Database and people:** schema, migrations, people CRUD page.
3. **Omron ingestion:** WebSocket subscription, registry mapping, grouping, dedupe, catch-up; measurements visible in the table.
4. **Assignment:** filters, per-row and bulk assign, unassign, delete.
5. **HA cleanup:** README section for recorder exclusion, "Purge HA history" action.
6. **Xiaomi scale** grouping, then **temperature**.
7. **Export:** database download and CSV.

Milestone 1 is done when a real cuff measurement appears in the table within a few seconds of its arrival in HA, can be assigned to a person, and the table filters by that person.

## Later (not part of this build)

Recorded here so the data model is not designed against them:

- Sync to phones (Apple Health via HealthKit, Android Health Connect, Samsung Health through Health Connect). This needs an installed app on each person's phone; HealthKit has no server API. Writes should use the measurement ID as the sync identifier so reassignments and deletions propagate.
- Assignment from a push notification ("who measured?") instead of the web UI.
- Suggesting a person for scale readings based on recent weights.
- Deciding whether measurements are deleted from the app once synced to the phones.
- Encryption at rest.
