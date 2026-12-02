# The Health Inbox shortcut, as a file

The shortcut that copies a person's measurements into Apple Health can be
put together by hand in the Shortcuts app, as `health_inbox/DOCS.md`
describes. This folder holds the same shortcut as a file, so that it does
not have to be built action by action.

- `build.py` writes the shortcut from a script. Run `make shortcut` after
  changing it.
- `Health Inbox.unsigned.shortcut` is what it writes. A test keeps the two
  in step.

The file holds no address and no key. It is the same for every phone.

## Signing it

An iPhone only accepts a shortcut file that Apple's tools have signed. That
takes a Mac that is signed in to iCloud:

```bash
shortcuts sign --mode anyone --input "shortcut/Health Inbox.unsigned.shortcut" --output "Health Inbox.shortcut"
```

```bash
open "Health Inbox.shortcut"
```

The second command adds it to the Shortcuts app on the Mac. With iCloud
sync on, it appears on the iPhone too. Sending the signed file to the phone
with AirDrop also works. The shortcut must be named exactly **Health
Inbox**, which it is when the signed file has that name.

Share it with the household from the Shortcuts app (Share, then Copy iCloud
Link) before you run it for the first time.

## Check it after adding

The file has not been confirmed on a phone. Open the shortcut in the editor
and compare it with the recipe in `health_inbox/DOCS.md`. Two kinds of
action were written without a real example to copy, and may arrive with
empty fields:

- **Store Content**, **Get Stored Content**, **Delete Stored Content**: the
  name must be `address` in all of them, and the content of each Store
  Content is the variable right above it (Shortcut Input in the first, the
  scanned code in the second). Leave Global Value off.
- **Log Health Sample**: the value, the date, and for a blood pressure both
  values, are keys of `Repeat Item`, as in the recipe.

If you correct anything, share the corrected shortcut as an iCloud link.
The exact form can be read from it and put into `build.py`, which makes the
file right for the next person.
