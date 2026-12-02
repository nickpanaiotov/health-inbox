"""What the "Health Inbox" shortcut does on an iPhone, as a script.

It fetches the samples waiting for one phone, "stores" them (here: remembers
them, where the shortcut would log them to Apple Health), and acknowledges
each one. Used by the tests, and from the command line to try a phone link
without a phone:

    python3 -m tests.fake_phone 'shortcuts://run-shortcut?name=…&text=…'

The argument is the pairing link, copied from the "Connect this phone" button
of the pairing page, or the address inside it (http://…/s/<key>).
"""

from __future__ import annotations

import json
import sys
import urllib.request
from urllib.parse import parse_qs, urlsplit

SAMPLES = ("weight", "blood_pressure", "heart_rate")
# The app is reached directly, as from a phone on the home network.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch(url: str) -> dict:
    with _OPENER.open(url, timeout=10) as response:
        return json.loads(response.read())


class FakePhone:
    def __init__(self, sync_url: str) -> None:
        self.sync_url = sync_url
        self.health: list[tuple[str, dict]] = []  # stands in for Apple Health

    def run(self, *, fail_after: int | None = None) -> int:
        """One run of the shortcut. Returns how many samples were stored.

        `fail_after` breaks the run off after that many samples, the way a
        phone leaving the Wi-Fi would.
        """
        listing = fetch(self.sync_url)
        stored = 0
        for name in SAMPLES:
            for sample in listing[name]:
                if fail_after is not None and stored >= fail_after:
                    return stored
                self.health.append((name, {k: v for k, v in sample.items() if k != "ack"}))
                fetch(sample["ack"])
                stored += 1
        return stored


def sync_url(link: str) -> str:
    """The address a pairing link carries, as the shortcut receives it."""
    if link.startswith("shortcuts://"):
        return parse_qs(urlsplit(link).query)["text"][0]
    return link


if __name__ == "__main__":
    phone = FakePhone(sync_url(sys.argv[1]))
    count = phone.run()
    for name, sample in phone.health:
        print(name, sample)
    print(f"{count} samples stored and acknowledged")
