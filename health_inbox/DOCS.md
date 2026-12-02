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
- **Phones**, reached from the People page: connect a person's iPhone so
  their measurements are copied into Apple Health.

Times are shown in your Home Assistant time zone and stored in UTC.

The sidebar entry is visible to administrators only. To show it to other
users, add `panel_admin: false` to the app's `config.yaml`.

## Sending measurements to an iPhone

A person's measurements can be copied into Apple Health on their iPhone. No
app is installed for this: a shortcut in Apple's Shortcuts app fetches the
measurements over the home network and logs them, and an automation runs it
by itself. The phone gets the shortcut while it is being connected.

What to know before you start:

- **Home network only.** The phone talks to the app directly, on port 8098
  of the Home Assistant machine. It works while the phone is on your Wi-Fi.
  Do not forward that port from the internet.
- **Plain HTTP unless you add a proxy.** By itself the connection is not
  encrypted, so someone who can listen in on your home network could read
  the values in transit. With a reverse proxy that holds a certificate the
  phone uses https; see "Using https through a reverse proxy" below.
- **No corrections.** A shortcut can add to Apple Health but cannot change
  or remove what it added. If you reassign or delete a measurement after it
  was sent, the app tells you, and you remove it in the Health app by hand.
- **What is sent.** Weight, blood pressure, and pulse as a heart rate.
  Impedance and the cuff's flags have no place in Apple Health.

### 1. Connect the phone

The phone needs iOS 27 or later.

1. In Health Inbox, open the **Phones** tab.
2. Choose the person the phone belongs to and press **Connect**. A name for
   the phone is optional. Untick "Also send what was measured before now" if
   only new measurements should go to the phone.
3. A code appears. Open the Camera on the phone, point it at the code, and
   tap the link it shows. A page opens on the phone.
4. Tap **Add the shortcut**, and add it in the Shortcuts app. This is needed
   once per phone. The shortcut is the same for everyone and holds no
   address and no key.
5. Go back to the page and tap **Connect this phone**. The shortcut runs,
   keeps the address and the phone's key in its own storage, and fetches for
   the first time.

From then on the shortcut reads what it kept. Nothing is saved in a file.

A phone that has the shortcut already can skip the page: run the shortcut,
and with no code kept yet it opens the camera for the code by itself. If you
are looking at Health Inbox on the phone itself, the pairing page has both
buttons next to the code.

The code is valid for 15 minutes, and the page says how long is left. The
app keeps only a fingerprint of the key, so a code that has run out cannot
be shown again: disconnect the phone and connect it once more.

The address in the code is the one your browser uses to reach Home
Assistant, so open the page from the home network, not from outside. If the
page is opened from outside, the internal address set in Home Assistant is
used. The page shows the address, and **Change the address** lets you save
another, for example the https address of a reverse proxy. A saved address
is used for every phone connected later.

On the first run iOS asks whether the shortcut may use the camera, connect
to the address, and write each kind of data to Health. Choose **Always
Allow**, or the automation will stop to ask.

iOS keeps what a shortcut stores together with the shortcut, and syncs it to
the person's other Apple devices. It can be seen and removed in the
shortcut's editor.

### 2. Let it run by itself

In the Shortcuts app, open **Automation** and add a personal automation,
for example **Wi-Fi**: when the phone joins your home network. Set it to
**Run Immediately** and let it run the **Health Inbox** shortcut. A time of
day works as well.

### Using https through a reverse proxy

The app's port speaks plain HTTP, and the app cannot make a certificate
that phones trust. If you already run a reverse proxy with such a
certificate, for example on a Synology NAS with a Let's Encrypt
certificate, let it forward to the app and give the phones its address:

1. In the proxy, add an entry that listens on https and forwards to
   `http://<address of the Home Assistant machine>:8098`. The simplest is
   to reuse the name you already have a certificate for and pick another
   port, for example `https://ha.example.com:8098`. A name of its own, such
   as `https://health.example.com`, works too if the certificate covers it.
   On a Synology NAS with DSM 7 this is under **Control Panel → Login
   Portal → Advanced → Reverse Proxy**.
2. In Health Inbox, connect a phone. On the page with the code, open
   **Change the address**, enter the https address and press **Save**. The
   code changes at once, and the address is remembered for the next phones.
3. A phone that was connected before keeps the address it scanned.
   Disconnect it and connect it again to move it to https.

What to know:

- The proxy must pass on the host name the phone asked for. That is the
  usual behaviour, and what a Synology does.
- Only the stretch between the phone and the proxy is encrypted. From the
  proxy to the app the connection stays plain HTTP, inside your network.
- If the proxy can be reached from the internet, so can this entry. Limit
  it to your home network in the proxy, on a Synology with an access
  control profile. Otherwise the key in the address is the only protection.

### Managing phones

The **Phones** tab lists each connected phone with its person, when it
last fetched, and how many measurements it has stored. The number in the
Phones column of the People page shows one person's phones. **Disconnect** makes a
phone's key useless at once. What the phone already stored stays there.

A measurement's page shows which phones it was sent to.

To turn phone sync off altogether, clear port 8098 under the app's
**Configuration → Network** in Home Assistant.

### Making the shortcut yourself

You do not need this: the pairing page hands the phone a ready-made
shortcut. If you would rather not add a shortcut from a link, there are two
ways to make the same one. Name it exactly **Health Inbox**, and share it
with the household before you run it for the first time, so that your own
phone's code cannot travel with it.

**Describe it to Siri.** In the Shortcuts app on iOS 27, start a new
shortcut and give this description. The ready-made shortcut was made this
way.

```text
Create a shortcut named "Health Inbox".

1. If Shortcut Input has any value, use Store Content to save it under the name "address", with Global Value off.
2. Get Stored Content named "address". If it has no value, Scan QR Code and Store Content the scanned text under "address". Then Get Stored Content "address" again.
3. Get Contents of URL for that stored address. The answer is JSON.
4. If the JSON value for "error" is "not found", Delete Stored Content "address" and stop the shortcut.
5. Repeat with each item in the JSON list "weight": Log Health Sample of type Weight, value = the item's "value" in kg, date = the item's "date". Then Get Contents of URL for the item's "ack".
6. Repeat with each item in the list "blood_pressure": Log Health Sample of type Blood Pressure, systolic = the item's "systolic" in mmHg, diastolic = the item's "diastolic" in mmHg, date = the item's "date". Then Get Contents of URL for the item's "ack".
7. Repeat with each item in the list "heart_rate": Log Health Sample of type Heart Rate, value = the item's "value", date = the item's "date". Then Get Contents of URL for the item's "ack".

Show no alerts, notifications or results.
```

Check what it made: each loop holds a Log Health Sample and a Get Contents
of URL, the values are keys of `Repeat Item`, and both values of the blood
pressure are in mmHg. A systolic value in Pa is stored in Health as 1.

**By hand.** In the Shortcuts app, create a shortcut and name it exactly **Health
Inbox**. Add these actions in this order. The names are the ones the
Shortcuts app uses in English; a few may be worded slightly differently on
your iOS version.

First, the code. The shortcut keeps it under the name `address`, and opens
the camera when it has none:

1. **If**: `Shortcut Input` `has any value`.
2. Inside the If: **Store Content**. Content: `Shortcut Input`. Name:
   `address`. Leave **Global Value** off, here and in the other Storage
   actions, so that the value belongs to this shortcut alone.
3. **End If** (it is added with the If; leave "Otherwise" empty or delete it).
4. **Get Stored Content**: name `address`.
5. **If**: `Stored Content` `does not have any value`.
6. Inside the If: **Scan QR or Barcode**, then **Store Content**. Content:
   the `QR/Barcode` that was scanned. Name: `address`.
7. **End If**.
8. **Get Stored Content**: name `address`.

Then the fetch:

9. **Get Contents of URL**: URL is the `Stored Content` from step 8.
10. **Get Dictionary Value**: get `Value` for `error` in `Contents of URL`.
11. **If**: that `Dictionary Value` `is` `not found`. Inside the If:
    **Delete Stored Content** with the name `address`, then **Stop This
    Shortcut**. **End If**. This makes a phone that was disconnected in
    Health Inbox ask for a new code on its next run.
12. **Get Dictionary Value**: get `Value` for `weight` in the `Contents of
    URL` of step 9.
13. **Repeat with Each** item in that `Dictionary Value`. Inside it:
    - **Log Health Sample**: Type `Weight`. Value: `Repeat Item`, and choose
      its key `value`; unit kg. Date: `Repeat Item`, key `date`.
    - **Get Contents of URL**: URL is `Repeat Item`, key `ack`.
14. **Get Dictionary Value**: `Value` for `blood_pressure` in the `Contents
    of URL` of step 9.
15. **Repeat with Each** item in it. Inside:
    - **Log Health Sample**: Type `Blood Pressure`. Systolic: `Repeat Item`,
      key `systolic`. Diastolic: `Repeat Item`, key `diastolic`. Date:
      `Repeat Item`, key `date`.
    - **Get Contents of URL**: `Repeat Item`, key `ack`.
16. **Get Dictionary Value**: `Value` for `heart_rate` in the `Contents of
    URL` of step 9.
17. **Repeat with Each** item in it. Inside:
    - **Log Health Sample**: Type `Heart Rate`. Value: `Repeat Item`, key
      `value`. Date: `Repeat Item`, key `date`.
    - **Get Contents of URL**: `Repeat Item`, key `ack`.

To read a key of `Repeat Item`, tap the variable after inserting it and
choose the key under "Get Value for Key".

The second "Get Contents of URL" in each loop tells the app that the phone
has stored that sample, so it is not sent again. If a run is cut off, the
next one continues where it stopped.

On iOS 26 and earlier there is no Storage. There, use **Save File** and
**Get File from Folder** with a file in the Shortcuts folder in place of
"Store Content" and "Get Stored Content".

### If it does not work

- **"Add the shortcut" shows an error.** The shortcut needs iOS 27. On an
  older iPhone, make it by hand as described above.
- **The shortcut does not open the camera.** It already holds a code.
  Disconnect the phone in Health Inbox and run the shortcut once: it drops
  the old code, and the next run asks for a new one. You can also remove
  `address` in the Storage view of the shortcut's editor.
- **"Connect this phone" does nothing.** Check that the shortcut exists and
  is named exactly "Health Inbox".
- **The shortcut cannot connect.** The phone must be on the home network and
  able to reach the address on the pairing page. Try the IP address of the
  Home Assistant machine in place of its name.
- **The https address does not work.** Check that the proxy entry forwards
  to port 8098 with HTTP as the destination protocol, and that the
  certificate covers the name in the address.
- **"Log Health Sample" rejects the date.** Put a **Get Dates from Input**
  action before it and use its result as the date.
- **Check the app's side without a phone.** The repository's README
  describes a small script that does what the shortcut does.

The ready-made shortcut was made on an iPhone and its steps are tested
against the app, but not what Apple Health does with them. Check the first
weight and blood pressure it stores in the Health app.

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
