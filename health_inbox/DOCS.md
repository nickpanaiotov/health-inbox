# Health Inbox

Health Inbox collects health measurements that arrive in Home Assistant,
stores them in its own database, and lets you say who each measurement
belongs to. Home Assistant is only the way in: the app holds the long-term
copy.

## Setup

### 1. Find the device IDs

For each device you want to watch, open **Settings → Devices & services →
Devices** in Home Assistant and click the device. The last part of the page
address is the device ID:

    …/config/devices/device/0a1b2c3d4e5f60718293a4b5c6d7e8f9

### 2. Configure the app

On the app's **Configuration** tab, list the devices:

```yaml
devices:
  - device_id: 0a1b2c3d4e5f60718293a4b5c6d7e8f9
    kind: omron_bp
  - device_id: 9f8e7d6c5b4a39281706f5e4d3c2b1a0
    kind: xiaomi_scale
    name: Bathroom scale
entity_overrides: []
log_level: info
```

| Option | Meaning |
|---|---|
| `devices[].device_id` | The Home Assistant device ID. |
| `devices[].kind` | `omron_bp`, `xiaomi_scale` or `temperature`. |
| `devices[].name` | Optional. Replaces the device's Home Assistant name in the app. |
| `entity_overrides` | Only if the automatic mapping is wrong. See below. |
| `log_level` | `debug`, `info`, `warning` or `error`. Measurement values are never logged. |

Start the app and open **Health** in the sidebar. The **Settings** page shows
each device, the entity found for every metric, and anything that could not
be mapped.

For an Omron cuff with hass-omron "users", watch the cuff's own device, not
a user's sub-device.

### 3. Entity overrides (only if needed)

The app reads Home Assistant's device and entity registries and matches each
entity to a metric by its translation key, unique ID or name. If Settings
shows a missing or wrong entity, force it:

```yaml
entity_overrides:
  - entity_id: sensor.my_cuff_sys
    metric: systolic
  - entity_id: sensor.something_else
    metric: ignore
```

Metrics: `measured_at`, `systolic`, `diastolic`, `pulse`, `irregular_pulse`,
`body_movement`, `cuff_fit`, `improper_position` (cuff); `weight`,
`impedance` (scale); `temperature`. Add `device_id` to an override when the
entity does not belong to a watched device.

### 4. More devices, and other brands

To add another device of a supported kind, add one more entry under
`devices` and restart the app.

A device from a different integration that measures the same thing can often
use an existing kind. Pick the closest `kind` and, if Settings shows entities
missing, map them with `entity_overrides`. This works when the device behaves
the way the kind expects:

| Kind | Expects |
|---|---|
| `omron_bp` | A timestamp entity that changes with every reading (`measured_at`), plus `systolic` and `diastolic`. Pulse and the flags are optional. |
| `xiaomi_scale` | A `weight` entity that changes once per weighing. Optionally an `impedance` entity that follows within 15 seconds. |
| `temperature` | One `temperature` entity whose every change is a reading. |

A device that fits none of these needs a new kind in the app's code. The
steps are in the repository's README, under "Adding devices and new kinds of
source".

## Removing the data from Home Assistant

The goal is that Home Assistant keeps no history of these values.

### Step 1: exclude the entities from the recorder

The **Settings** page prints the exact list for your devices, ready to paste.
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
confirm. It calls `recorder.purge_entities` with `keep_days: 0`.

Do step 1 first. Otherwise Home Assistant starts a new history with the next
reading.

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
- **Settings**: connection status, devices, the recorder list, purge, and
  export (the SQLite database, or a CSV of any filtered view).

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
  same stabilized weight, or two temperature readings are identical, the
  second produces no event and is not recorded. An impedance equal to the
  previous one is also missed, so that weighing is stored without it.
- **While the app is stopped** only the latest reading per device is
  recovered at the next start. Older ones taken in between are lost. A scale
  or temperature reading equal to the last one the app saw is treated as
  already known.
- **The scale has no clock.** A weighing's time is the moment Home Assistant
  received the stabilized weight.
