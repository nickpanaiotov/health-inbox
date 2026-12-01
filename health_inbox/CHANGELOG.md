# Changelog

## 0.2.0

- New **Devices** page. It lists the devices Home Assistant has, works out
  what each one is from its sensors, and lets you choose which to collect
  from with one click. Devices the app cannot handle are listed as
  unsupported, with the reason.
- The `devices` option is gone, and with it the need to look up device IDs
  and pick a kind. Devices that 0.1.0 was already collecting from stay
  watched; the option itself is no longer read.
- Kinds are generic. A device is a blood pressure monitor, a scale or a
  temperature sensor, whatever its brand. Any sensor with the `weight`
  device class makes a scale.
- Watching and unwatching take effect at once, without a restart.

## 0.1.0

First version.

- Ingests blood pressure (Omron via hass-omron), body composition (Xiaomi
  scale) and temperature readings from Home Assistant state changes.
- Measurements table with filters, per-row and bulk assignment, detail page
  with derived figures, delete with confirmation.
- People: create, rename, archive, delete.
- Settings: connection status, entity mapping, recorder exclusion list,
  "Purge HA history", database and CSV export.
- App icon and logo.
