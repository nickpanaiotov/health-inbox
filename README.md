# Health Inbox

A Home Assistant app (formerly "add-on") that takes health measurements out
of Home Assistant, stores them in its own SQLite database, and lets a person
assign each measurement to a household member through a web UI.

- Blood pressure from an Omron cuff through [hass-omron](https://github.com/eigger/hass-omron)
- Weight and impedance from a Xiaomi Mi Body Composition Scale (core Xiaomi BLE integration)

The app exists to bring the household's Bluetooth devices together in one
place. A device that is served well enough by its own app, such as a
Withings thermometer, is left to that app.

The app is the system of record. Home Assistant is only the ingestion path.

A person's measurements can be copied on into Apple Health on their iPhone,
through a shortcut in Apple's Shortcuts app and without installing an app.

User documentation, including how to exclude the entities from the recorder
and purge their history, is in [`health_inbox/DOCS.md`](health_inbox/DOCS.md).

## Install

**As a custom repository:** in Home Assistant go to **Settings → Apps → App
store**, open the menu, choose **Repositories**, and add this repository's
URL. Then install **Health Inbox**. The repository has to be public.

The repository must use Git's SHA-1 object format. Home Assistant can
install from a SHA-256 repository but cannot update from it: "Check for
updates" then reports no updates, and the Supervisor log shows
`BadName: Ref '…' did not resolve to an object`. This repository was
recreated as SHA-1 for that reason, with the same history under new commit
hashes. GitHub fixes the format when a repository is created
(`hash_algorithm` in its API) and cannot change it afterwards.

**From the local folder during development:** copy the `health_inbox/`
folder into `/local_apps` on the Home Assistant machine (Samba or SSH app),
then **Check for updates** in the app store.

Then open the app and choose the devices on its Devices page, as described
in [`DOCS.md`](health_inbox/DOCS.md).

## Design in one page

- **No third-party dependencies.** Python standard library only: `sqlite3`,
  `http.server`, `asyncio`, `string.Template`. The standard library has no
  WebSocket client, so `app/ws.py` implements the small part of RFC 6455 the
  Home Assistant API needs. No JavaScript framework and no build step; the
  UI is plain server-rendered HTML forms with a few lines of optional script.
- **One container** holds the backend, the UI and the database at
  `/data/health.db`.
- **Phone sync without an app.** Apple Health can only be written from the
  phone, and App Clips, widgets and web pages cannot do it. A shortcut can.
  The app offers each person's measurements on a second port, to a phone
  that holds a key. The shortcut scans a QR code for the address and the
  key and keeps them itself, so there is no key to copy; `app/qr.py` generates that code, since
  the standard library has no QR encoder either.
- **Stores what the device measured.** Pulse pressure, mean arterial
  pressure and the blood pressure category are computed when a page is
  shown.
- **Relative links everywhere**, so the same pages work at
  `http://localhost:8099/` and behind the ingress path prefix.

```
repository.yaml
assets/               icon.svg and logo.svg, the sources of the two PNGs below
shortcut/             a readable copy of the iPhone shortcut that phones add from a link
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
    qr.py            QR code generator, for the pairing code
    sync.py          the phone sync API and its listener
    ha.py            Home Assistant WebSocket session and REST call
    ingest.py        subscription, device list, catch-up, reconnect
    sources.py       per-kind detection, entity mapping and grouping rules
    present.py       summaries and derived figures
    render.py, web.py, templates/, static/
  tests/
    fake_ha.py       fake Home Assistant: test fixture and dev target
    fake_phone.py    does what the phone's shortcut does: test fixture and dev tool
    fixtures/        registry, states, scenarios, state-change sequences
```

## Development

Requires Python 3 only (tested with 3.13 and 3.14). Nothing to install.

```bash
make test
```

### Daily work: the fake Home Assistant

The fake speaks the parts of the Home Assistant WebSocket and REST APIs the
app uses, and replays scenarios for the cuff and the scale with fresh
timestamps and invented values. In one terminal:

```bash
make fake-ha
```

In another:

```bash
make run
```

The UI is at <http://localhost:8099>. Open **Devices** and press **Watch** on
the fake cuff and scale; their readings then arrive as the fake replays its
scenarios. The fake also has a thermometer and a plug, which are listed as
unsupported. The database is `.local/fake.db`.

### Against the real Home Assistant

The app reads two settings from the environment. Under the Supervisor they
are not set and default to the Supervisor's proxy; no other code path
differs between the two modes.

| Variable | Default | Meaning |
|---|---|---|
| `HA_URL` | `http://supervisor/core` | Base URL. The WebSocket URL is derived from it (`…/api/websocket`). |
| `HA_TOKEN` | `$SUPERVISOR_TOKEN` | Access token. |
| `DB_PATH` | `/data/health.db` | Database file. |
| `OPTIONS_PATH` | `/data/options.json` | The app options, which hold only `log_level`. A missing file means the default. |
| `HOST`, `PORT` | `0.0.0.0`, `8099` | Where the UI listens. |
| `ALLOWED_CLIENTS` | empty (anyone) | Comma-separated client addresses allowed to use the UI. `run.sh` sets it to the ingress address `172.30.32.2`. |
| `SYNC_PORT` | `8098` | Where phones fetch their measurements. `0` turns phone sync off. |
| `SYNC_HOST` | same as `HOST` | Interface the phone sync port listens on. |

1. Copy `.env.example` to `.env` and put a long-lived access token in it.
2. Run `make run-real` and choose the devices on the app's Devices page.
   Real readings go to `.local/health.db`.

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

### Phone sync without a phone

`make run` also opens the phone sync port, on `localhost:8098`. To try it,
add a person, assign them a few of the fake's readings, open their Phones
page and press **Connect**. Then copy the address of the **Connect this
phone** button and hand it to the script that does what the shortcut does:

```bash
cd health_inbox && python3 -m tests.fake_phone 'shortcuts://run-shortcut?…'
```

It prints the samples a phone would store and acknowledges them, so a second
run prints none.

## Adding devices and new kinds of source

A kind names what is measured (`blood_pressure`, `body_composition`), not a
brand. The same word is the kind of a device and of
the measurements it produces. Nobody types a kind: the app detects it from a
device's entities.

**Another device of a kind the app knows** needs no code. It shows up on the
app's Devices page with a Watch button.

**A device from another integration that measures the same thing** (another
brand of scale, say) is usually detected as well, because entities are also
matched by the `weight` device class and by the usual endings of entity
IDs. If it is listed as unsupported, its Sensors page in
the app lets the user say what each sensor is, from menus. The table in
[`DOCS.md`](health_inbox/DOCS.md) says what each kind expects of a device.
To support an integration's own keys out of the box, add them to that
kind's rule table in `app/sources.py`.

**A new kind of source** (a glucose meter, an oximeter) is a code change.
All paths are inside `health_inbox/`.

1. **Declare the kind.** Add its name to `KINDS` in `app/sources.py`. The
   order of that tuple is the order in which kinds are tried when a device's
   kind is detected, so put a more specific kind before a more general one.
2. **Map entities to metrics.** In `app/sources.py`, add `_Rule` entries
   like `_BLOOD_PRESSURE_RULES`. Each one says how to recognise the entity
   for one metric: by translation key, by a fragment of the unique ID, or by
   the end of the entity ID. Use them for the new kind in `resolve_mapping`,
   and list the metrics the kind cannot work without in `REQUIRED_METRICS`:
   a device is of this kind when all of them are found. Add the kind's
   metrics to `KIND_METRICS`, which fills the menus of the Sensors page.
   Take the keys from
   the integration's source instead of guessing entity IDs. Entities that
   are not ingested but hold the same health values, such as derived
   sensors, go into the mapping's `related` list, which puts them in the
   recorder exclusion and the purge.
3. **Write the grouping rule.** Still in `app/sources.py`, add a `Grouper`
   subclass, set its `kind` attribute to the kind's name, and register it
   under that name in `GROUPERS`. `on_state` receives each state change of a
   mapped entity and returns the readings that are complete. `catch_up`
   receives the current states after the app connects. A rule that has to
   wait, for a second entity or for values to settle, also implements
   `flush` and `next_deadline`. `ScaleGrouper` is the shorter of the two
   examples.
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
   to the fake's `registry.json` and `states.json`, and give it a scenario
   in `tests/fixtures/scenarios`. Use invented values only. Mention the new
   kind in the table in `DOCS.md`.

Nothing else changes. The database stores any metric without a schema
change, and the Devices page, the kind filter, the detail page, the CSV
export, the recorder list and the purge pick the new kind up on their own.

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
- **Repository updates.** The Supervisor's clone and update steps
  (GitPython 3.2.1) were replayed against this repository: a clone at 0.1.0
  updates to 0.2.0. The same steps fail on a SHA-256 repository, which is
  what the first repository was.
- **The pairing code.** The QR generator was checked against two
  independent decoders (zxing-cpp and OpenCV): 160 codes covering all 40
  versions at both levels read back exactly, and the code on the real
  pairing page was decoded from a screenshot. A scripted phone then used
  the decoded address to fetch and acknowledge its samples.
- **The image** builds and the app runs in it with a simulated Supervisor:
  options file, `SUPERVISOR_TOKEN`, a host named `supervisor`, and the
  ingress source address.

Confirmed on the real system:

- **Supervisor.** It accepted the manifest and rendered the options form,
  updated the app through this repository, and serves the pages behind
  ingress.
- **Detection.** The real cuff is read as a blood pressure monitor and the
  real scale as a scale.
- **In use.** The owner reported on version 0.4.0 that everything works,
  with one doubt: after a purge, old values were still visible as Home
  Assistant's long-term statistics. Version 0.4.1 clears those too.

Still to do on the real system:

- **The shortcut on a real iPhone.** The shortcut was made on an iPhone
  and its steps are tested against the app, but it has not been run there
  against the real app. To confirm: the Storage actions keep the code
  between runs, "Log Health Sample" stores the weight, blood pressure and
  heart rate with the right values and dates, and the automation runs
  unattended. `shortcut/README.md` names the one doubtful field.
- **The sync port on a real Supervisor.** Port 8098 is declared in the
  manifest; that Home Assistant publishes it has not been confirmed.
- **Purging statistics.** The purge now also clears long-term statistics,
  with a command taken from Home Assistant's source and tested against the
  fake only. Confirm that the old values are gone after running it.
- **Real event order.** With `log_level: debug` the app logs each watched
  state change (entity only, never the value), which shows the order and
  timing of a real reading.

## Icon and logo

`health_inbox/icon.png` (256×256) and `health_inbox/logo.png` (500×200,
transparent background) are rendered from the SVG files in `assets/`. The
logo's wordmark is set in Inter SemiBold; render it on a machine that has
the font, or the fallback font changes its width.
