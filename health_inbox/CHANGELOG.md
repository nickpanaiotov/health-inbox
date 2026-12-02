# Changelog

## 0.5.2

- The ready-made shortcut stored the systolic value of a blood pressure in
  the wrong unit, and Apple Health showed it as 1. "Add the shortcut" now
  leads to a corrected shortcut.
- If you added the shortcut from 0.5.0 or 0.5.1: open it in the Shortcuts
  app and set the unit of the first value of the blood pressure action to
  mmHg, or delete it and add it again from the pairing page. The wrong
  entries stay in Apple Health until you remove them there. To send the
  blood pressures again, disconnect the phone and connect it once more.

## 0.5.1

- A **Phones** tab. It lists every connected phone with its person and has
  the form to connect one. Before, the only way in was the number in the
  Phones column of the People page.

## 0.5.0

- Phone sync. A person's weight, blood pressure and pulse can be copied
  into Apple Health on their iPhone, with a shortcut in Apple's Shortcuts
  app and no app to install. The documentation has the steps.
- A phone is connected on its person's new **Phones** page: scan the code
  there with the Camera, add the ready-made shortcut from the page that
  opens, and tap **Connect this phone**. The shortcut keeps the code in its
  own storage, which needs iOS 27. The code carries the
  address your browser uses to reach Home Assistant and the phone's own key,
  so there is no key to copy and no file on the phone. Each phone has its
  own key, which can be revoked there.
- The app now listens on a second port, 8098, for phones on the home
  network. It serves nothing but the sync calls, and nothing at all until a
  phone is connected. Clear the port in the app's Network settings to turn
  it off.
- That port speaks plain HTTP. For https, put a reverse proxy that holds a
  certificate in front of it and save the proxy's address under **Change the
  address** on the page with the code. The documentation has the steps.
- A measurement's page shows which phones it was sent to, and reassigning
  or deleting a sent measurement says that the phone has to be corrected by
  hand.

## 0.4.1

- "Purge HA history" now also clears Home Assistant's long-term statistics
  for the watched sensors. Before, it removed only the state history, and
  old values stayed visible as hourly statistics. If you ran the purge
  earlier, run it once more.
- The result of a purge says how many sensors had statistics removed, and
  reports it when Home Assistant did not finish in time.

## 0.4.0

- Temperature is no longer collected. The app is for the Bluetooth cuff and
  scale; a thermometer with its own app is left to that app. Temperature
  sensors are now listed as unsupported, which also keeps room sensors and
  thermostats out of the list of devices to watch.
- Temperature measurements collected by earlier versions are kept and stay
  visible. A temperature device that was being watched is shown as no longer
  supported and can be removed with "Stop watching".

## 0.3.0

- Every device has a **Sensors** page. It lists the device's sensors with
  what each reads now and what the app uses it for, and a menu per sensor to
  set it by hand: a metric, "Do not use", or back to "Automatic".
- The `entity_overrides` option is gone. Typing entity IDs into Home
  Assistant's Configuration tab was the last free-text setup step; that tab
  now holds only the log level. Overrides entered there under 0.2.0 are not
  carried over.
- Fix: refreshing the device list twice within one second no longer reports
  that Home Assistant did not answer.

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
