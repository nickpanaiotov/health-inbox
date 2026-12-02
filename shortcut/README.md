# The Health Inbox shortcut

The shortcut that copies a person's measurements into Apple Health on their
iPhone. Phones get it from Apple's page for it while they are being
connected:

https://www.icloud.com/shortcuts/b1f6312c3fb040cd852d74fb3aa4c1a2

The app offers that link on the pairing page and on the page a phone sees
after scanning the code. It is `SHORTCUT_LINK` in `health_inbox/app/sync.py`.

## What is in this folder

`Health Inbox.unsigned.shortcut` is a readable copy of what the link
serves: the list of the shortcut's 29 actions as a property list. It is
here so that the shortcut can be reviewed, and so that the tests can run it.
`health_inbox/tests/shortcut_runner.py` follows the actions step by step
against the app, with real requests, and stands in only for the iPhone
itself: the camera, the shortcut's Storage, and Apple Health.

The shortcut holds no address and no key. It is the same for every phone.

## Where it came from

It was made on iOS 27 by describing it to Siri in the Shortcuts app. The
description is in `health_inbox/DOCS.md`, under "Making the shortcut
yourself".

## What was checked on a phone

The owner added the shortcut from its link on iOS 27 and connected a phone
with it. Weights, blood pressures and heart rates arrived in Apple Health.

The first version, as Siri generated it, gave the systolic value of the
blood pressure the unit `Pa` and the diastolic `mmHg`. Health stored a
systolic 128 as 1. The owner set the unit to mmHg and shared the shortcut
again; that is the only difference between the two versions, and a test now
requires mmHg for both values.

Not confirmed yet: that a personal automation runs it unattended.

## Replacing it

1. Change the shortcut on an iPhone and share it (Share, then Copy iCloud
   Link). Share it from a phone that has not run it, or check that the copy
   holds no stored code.
2. The link ends in an id. `https://www.icloud.com/shortcuts/api/records/<id>`
   answers with a record whose `fields.shortcut.value.downloadURL` is the
   unsigned shortcut. Save it here as a property list in XML form.
3. Put the new link in `SHORTCUT_LINK` and run the tests.

## Without the link

A copy of the file can be signed on a Mac that is signed in to iCloud, and
added from there:

```bash
shortcuts sign --mode anyone --input "shortcut/Health Inbox.unsigned.shortcut" --output "Health Inbox.shortcut"
```

```bash
open "Health Inbox.shortcut"
```
