"""The QR generator. Its output was checked once against two independent
decoders (zxing-cpp and OpenCV) for every version and both levels; the
fingerprints below pin that verified output."""

import hashlib
import unittest
from xml.dom import minidom

from app import qr

PAIRING_LINK = (
    "shortcuts://run-shortcut?name=Health%20Inbox&input=text&text="
    "http%3A%2F%2Fhomeassistant.local%3A8098%2Fs%2FA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v"
)


def fingerprint(modules):
    bits = "".join("1" if dark else "0" for row in modules for dark in row)
    return hashlib.sha256(bits.encode()).hexdigest()[:16]


class QrTests(unittest.TestCase):
    def test_verified_codes_do_not_change(self):
        cases = (
            ("HELLO WORLD", "M", 21, "f516d851861750f4"),
            (PAIRING_LINK, "M", 49, "475b4311d79fc5e5"),
            ("x", "L", 21, "bde62c08cc481a13"),
        )
        for text, level, size, expected in cases:
            modules = qr.matrix(text, level)
            self.assertEqual(len(modules), size)
            self.assertEqual(fingerprint(modules), expected, text[:30])

    def test_capacities_match_the_standard(self):
        # Bytes that fit in byte mode, from the tables of ISO/IEC 18004.
        known = {(1, "L"): 17, (1, "M"): 14, (2, "L"): 32, (5, "M"): 84, (10, "L"): 271,
                 (10, "M"): 213, (20, "M"): 666, (40, "L"): 2953, (40, "M"): 2331}
        for (version, level), capacity in known.items():
            self.assertEqual(qr.pick_version(capacity, level), version)
            if version < 40:
                self.assertEqual(qr.pick_version(capacity + 1, level), version + 1)
        with self.assertRaises(qr.QrError):
            qr.matrix("x" * 2954, "L")
        with self.assertRaises(qr.QrError):
            qr.matrix("x", "H")  # only L and M are implemented

    def test_fixed_patterns_are_in_place(self):
        for text in ("x", PAIRING_LINK, "y" * 400):
            modules = qr.matrix(text)
            size = len(modules)
            self.assertTrue(all(len(row) == size for row in modules))
            self.assertEqual((size - 17) % 4, 0)
            finder = ["1111111", "1000001", "1011101", "1011101", "1011101", "1000001", "1111111"]
            for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
                found = ["".join("1" if modules[top + y][left + x] else "0" for x in range(7)) for y in range(7)]
                self.assertEqual(found, finder)
            # Timing patterns alternate between the finders.
            self.assertEqual([modules[6][x] for x in range(8, size - 8)], [x % 2 == 0 for x in range(8, size - 8)])
            self.assertEqual([modules[y][6] for y in range(8, size - 8)], [y % 2 == 0 for y in range(8, size - 8)])
            self.assertTrue(modules[size - 8][8])  # the module that is always dark

    def test_alignment_positions(self):
        self.assertEqual(qr._alignment_positions(1), [])
        self.assertEqual(qr._alignment_positions(7), [6, 22, 38])
        self.assertEqual(qr._alignment_positions(32), [6, 34, 60, 86, 112, 138])
        self.assertEqual(qr._alignment_positions(40), [6, 30, 58, 86, 114, 142, 170])

    def test_reed_solomon_known_answer(self):
        # The worked example of the standard: "01234567" at version 1-M.
        data = [0x10, 0x20, 0x0C, 0x56, 0x61, 0x80, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11]
        self.assertEqual(
            qr._remainder(data, qr._divisor(10)),
            [0xA5, 0x24, 0xD4, 0xC1, 0xED, 0x36, 0xC7, 0x87, 0x2C, 0x55],
        )

    def test_non_ascii_text_is_utf8(self):
        self.assertEqual(len(qr.matrix("Ана — 72,4 кг")), 25)  # 22 bytes need version 2

    def test_svg_is_dark_on_white_with_a_quiet_zone(self):
        image = qr.svg("HELLO WORLD", title="Pairing <code>")
        document = minidom.parseString(image.replace("<code>", "code"))
        root = document.documentElement
        self.assertEqual(root.getAttribute("viewBox"), "0 0 29 29")  # 21 modules + 4 on each side
        rect = root.getElementsByTagName("rect")[0]
        self.assertEqual((rect.getAttribute("fill"), rect.getAttribute("width")), ("#fff", "29"))
        path = root.getElementsByTagName("path")[0]
        self.assertEqual(path.getAttribute("fill"), "#000")
        dark = sum(sum(row) for row in qr.matrix("HELLO WORLD"))
        self.assertEqual(path.getAttribute("d").count("M"), dark)
        self.assertTrue(path.getAttribute("d").startswith("M4,4h1v1h-1z"))  # top-left module, after the border


if __name__ == "__main__":
    unittest.main()
