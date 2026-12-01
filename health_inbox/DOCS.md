# Health Inbox

Health Inbox collects health measurements that arrive in Home Assistant,
stores them in its own database, and lets you say who each measurement
belongs to. Home Assistant is only the way in: the app holds the long-term
copy.

## Setup

### 1. Choose the devices

Start the app, open **Health** in the sidebar and go to **Devices**. The page
lists every device Home Assistant knows, and the app works out what each one
is from its sensors:

- A **blood pressure monitor** or a **scale** gets a **Watch** button. Press it for each device the app should collect from.
  Collection starts at once; nothing needs a restart.
- Anything else is listed as **Unsupported**, under "devices the app does not
  support", with the reason.

Use the filter box to find a device by name, maker or model. Press
**Refresh list** after pairing a new device in Home Assistant.

One thing to watch for: hass-omron "users". If you set up users for an Omron
cuff, each user is listed as its own device, marked "part of" the cuff.
Watch the cuff itself, which sees every measurement.

**Stop watching** removes a device from collection at any time. Its
measurements are kept.

### 2. Check the mapping

Each watched device shows which Home Assistant entity feeds each metric, and
under **Entities not ingested** the ones that are left out and why.

### 3. What makes a device supported

The app does not know brands. It looks at what a device reports:

| Type | Recognised by | How readings are taken |
|---|---|---|
| Blood pressure monitor | A timestamp entity that changes with every reading (`measured_at`), plus `systolic` and `diastolic`. Pulse and the flags are optional. | One reading each time the timestamp changes. |
| Scale | A `weight` sensor. | One reading each time the weight changes, with an `impedance` value if one follows within 15 seconds. |

The types are tried in that order, so a monitor that also reports a weight
is still a monitor. Entities are matched by the keys of hass-omron and
Xiaomi BLE, by the usual endings of entity IDs (`_systolic`, `_weight`, …),
and by the `weight` device class, so another brand often works without any
setup.

Temperature is not collected. Version 0.3 and earlier could watch a
temperature sensor; that was removed, because the app is for the
household's Bluetooth devices and the thermometer is served well enough by
its own app. Temperature readings collected before the update stay in the
database and in the table.

### 4. Setting sensors by hand (only if needed)

Every device in the list has a **Sensors** link. It opens a page with each
sensor of that device: its name, what it reads right now, what the app uses
it for, and a menu.

Leave the menus on **Automatic** unless something is wrong:

- A device is listed as **Unsupported** although it measures blood pressure
  or weight. Pick what each of its sensors is, for example
  "Weight", and save. The page then says what the device is read as.
- A watched device uses the wrong sensor, or two sensors compete for the
  same thing. Set the wrong one to **Do not use**.

Saving takes effect at once. Setting every menu back to **Automatic** undoes
it.

A device that reports something else altogether needs a new kind in the
app's code. The steps are in the repository's README, under "Adding devices
and new kinds of source".

### The Configuration tab

Nothing has to be set on the app's **Configuration** tab in Home Assistant.
It holds one option, `log_level` (`debug`, `info`, `warning` or `error`).
Measurement values are never logged.

Earlier versions asked for devices (0.1) and entity overrides (0.2) there.
Both are gone, because that form cannot offer lists to pick from. Devices
that were already being collected from stay watched; overrides typed there
are not carried over and can be set again on the Sensors page.

## Removing the data from Home Assistant

The goal is that Home Assistant keeps no history of these values.

### Step 1: exclude the entities from the recorder

The **Settings** page prints the exact list for the watched devices, ready to paste.
It includes the measured entities and the ones derived from them (pulse
pressure, estimated MAP, BP category, the non-stabilized weight). Add it to
`configuration.yaml` and restart Home Assistant:

```yaml
recorder:
  exclude:
    entities:
      - sensor.hem_7600t_e_21e8_measured_at
      - sensor.hem_7600t_e_21e8_systolic
      # … the rest of the list from the Settings page
```

If you already have a `recorder:` section, merge the entries into it. After
the restart Home Assistant stops writing history for these entities, and
they drop out of the logbook and history views.

### Step 2: purge what was already recorded

On **Settings**, choose **Purge HA history**. The page shows which Home
Assistant instance it will act on and which entities, and asks you to
confirm. It removes both things Home Assistant keeps about them:

- **The state history**, with `recorder.purge_entities` and `keep_days: 0`.
  Home Assistant does this in the background.
- **The long-term statistics**: an hourly minimum, mean and maximum per
  sensor. A history purge alone leaves these behind, and Home Assistant
  never deletes them by itself. With a few readings a day they are close to
  a list of your measurements, and the History view falls back to them once
  the state history is gone.

The result line says how many sensors had statistics removed. If Home
Assistant was busy and did not finish in time, it says so; run the purge
again a minute later.

Do step 1 first. Otherwise Home Assistant starts a new history, and new
statistics, with the next reading.

Before version 0.4.1 the purge removed the state history only. If you ran it
then, run it once more.

### What stays in Home Assistant

Each sensor's current value, which Home Assistant restores after a restart.
That is one value per sensor, not a history, and the integrations need it.

## Using the app

- **Measurements** lists every reading, newest first. The default view shows
  unassigned readings. Filter by person, kind and date; the filters are part
  of the address, so a view can be bookmarked.
- Assign a reading with the menu in its row, or tick several rows and use
  **Assign selected to**. Choosing **Unassigned** removes the assignment.
- Click a reading's time for its details: every stored value, figures
  derived from them (computed on the page, never stored), and **Delete**.
- **People**: add, rename, archive. Archived people leave the assign menus
  but keep their measurements and remain a filter. A person can be deleted
  only while they have no measurements.
- **Devices**: choose what to collect from, see how each device is read, and
  set a sensor by hand where the app got one wrong.
- **Settings**: connection status, the recorder list, purge, and export (the
  SQLite database, or a CSV of any filtered view).

Times are shown in your Home Assistant time zone and stored in UTC.

The sidebar entry is visible to administrators only. To show it to other
users, add `panel_admin: false` to the app's `config.yaml`.

## Backups

The database is `/data/health.db` and is part of Home Assistant backups.
The app stops for a moment while a backup is taken so the copy is
consistent, then catches up when it starts again.

## Limits to know about

- **The cuff is polled.** Each poll delivers the newest record only. Two
  measurements taken back to back can lose the first one. This is a limit of
  the cuff and integration, not something the app can fix.
- **Identical values in a row.** Home Assistant reports a state *change*
  only when the value differs. If two weighings in a row show exactly the
  same stabilized weight, the second produces no event and is not recorded. An impedance equal to the
  previous one is also missed, so that weighing is stored without it.
- **While the app is stopped** only the latest reading per device is
  recovered at the next start. Older ones taken in between are lost. A scale
  reading equal to the last one the app saw is treated as already known.
- **The scale has no clock.** A weighing's time is the moment Home Assistant
  received the stabilized weight.
