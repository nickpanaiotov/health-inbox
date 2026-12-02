"""QR code generation, enough to show a pairing link on screen.

The standard library has no QR encoder and the project takes no third-party
packages, so this module implements the part of ISO/IEC 18004 it needs: byte
mode, error correction levels L and M, all 40 versions, the eight masks with
the standard penalty rules, and SVG output.
"""

from __future__ import annotations

# Error correction codewords per block, and number of blocks, by version.
# Index 0 is unused; versions run from 1 to 40.
_ECC_PER_BLOCK = {
    "L": (0, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28,
          28, 28, 30, 30, 26, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
    "M": (0, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26,
          26, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28),
}
_BLOCKS = {
    "L": (0, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8,
          8, 9, 9, 10, 12, 12, 12, 13, 14, 15, 16, 17, 18, 19, 19, 20, 21, 22, 24, 25),
    "M": (0, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16,
          17, 17, 18, 20, 21, 23, 25, 26, 28, 29, 31, 33, 35, 37, 38, 40, 43, 45, 47, 49),
}
# The two bits that name the level in the format information.
_FORMAT_BITS = {"L": 1, "M": 0}

_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


class QrError(ValueError):
    """The text does not fit in a QR code."""


def _raw_modules(version: int) -> int:
    """Modules left for data and error correction once the fixed patterns are placed."""
    result = (16 * version + 128) * version + 64
    if version >= 2:
        aligns = version // 7 + 2
        result -= (25 * aligns - 10) * aligns - 55
        if version >= 7:
            result -= 36
    return result


def data_capacity(version: int, level: str) -> int:
    """Data codewords (bytes) a version holds at a level, before the header."""
    return _raw_modules(version) // 8 - _ECC_PER_BLOCK[level][version] * _BLOCKS[level][version]


def _count_bits(version: int) -> int:
    return 8 if version <= 9 else 16


def pick_version(length: int, level: str) -> int:
    """The smallest version that holds `length` bytes in byte mode."""
    for version in range(1, 41):
        if 4 + _count_bits(version) + 8 * length <= 8 * data_capacity(version, level):
            return version
    raise QrError(f"{length} bytes do not fit in a QR code at level {level}")


# --- Reed-Solomon over GF(256), polynomial x^8 + x^4 + x^3 + x^2 + 1 --------


def _multiply(x: int, y: int) -> int:
    z = 0
    for bit in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> bit) & 1) * x
    return z


def _divisor(degree: int) -> list[int]:
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _multiply(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _multiply(root, 2)
    return result


def _remainder(data: list[int], divisor: list[int]) -> list[int]:
    result = [0] * len(divisor)
    for byte in data:
        factor = byte ^ result.pop(0)
        result.append(0)
        for index, coefficient in enumerate(divisor):
            result[index] ^= _multiply(coefficient, factor)
    return result


# --- codewords --------------------------------------------------------------


def _data_codewords(payload: bytes, version: int, level: str) -> list[int]:
    capacity = 8 * data_capacity(version, level)
    bits: list[int] = []

    def put(value: int, width: int) -> None:
        bits.extend((value >> shift) & 1 for shift in range(width - 1, -1, -1))

    put(0b0100, 4)  # byte mode
    put(len(payload), _count_bits(version))
    for byte in payload:
        put(byte, 8)
    put(0, min(4, capacity - len(bits)))  # terminator
    put(0, -len(bits) % 8)
    pad = 0xEC
    while len(bits) < capacity:
        put(pad, 8)
        pad ^= 0xEC ^ 0x11
    return [int("".join(map(str, bits[i : i + 8])), 2) for i in range(0, len(bits), 8)]


def _with_error_correction(data: list[int], version: int, level: str) -> list[int]:
    """Split the data into blocks, add error correction, and interleave."""
    blocks = _BLOCKS[level][version]
    ecc_length = _ECC_PER_BLOCK[level][version]
    raw = _raw_modules(version) // 8
    short_blocks = blocks - raw % blocks
    short_length = raw // blocks
    divisor = _divisor(ecc_length)
    parts: list[list[int]] = []
    start = 0
    for index in range(blocks):
        size = short_length - ecc_length + (0 if index < short_blocks else 1)
        chunk = data[start : start + size]
        start += size
        ecc = _remainder(chunk, divisor)
        if index < short_blocks:
            chunk = chunk + [0]  # placeholder so all blocks have one length
        parts.append(chunk + ecc)
    result: list[int] = []
    for position in range(len(parts[0])):
        for index, part in enumerate(parts):
            # Skip the placeholder of the short blocks.
            if position != short_length - ecc_length or index >= short_blocks:
                result.append(part[position])
    return result


# --- the matrix ---------------------------------------------------------------


def _alignment_positions(version: int) -> list[int]:
    if version == 1:
        return []
    count = version // 7 + 2
    step = 26 if version == 32 else (version * 4 + count * 2 + 1) // (count * 2 - 2) * 2
    size = version * 4 + 17
    return [6] + [size - 7 - index * step for index in range(count - 2, -1, -1)]


class _Matrix:
    def __init__(self, version: int, level: str) -> None:
        self.version = version
        self.level = level
        self.size = version * 4 + 17
        self.dark = [[False] * self.size for _ in range(self.size)]
        self.fixed = [[False] * self.size for _ in range(self.size)]
        self._draw_fixed_patterns()

    def _set(self, x: int, y: int, dark: bool) -> None:
        self.dark[y][x] = dark
        self.fixed[y][x] = True

    def _draw_fixed_patterns(self) -> None:
        size = self.size
        for index in range(size):  # timing patterns
            self._set(6, index, index % 2 == 0)
            self._set(index, 6, index % 2 == 0)
        for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):  # finders with separators
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < size and 0 <= y < size:
                        self._set(x, y, max(abs(dx), abs(dy)) not in (2, 4))
        positions = _alignment_positions(self.version)
        last = len(positions) - 1
        for i, cy in enumerate(positions):
            for j, cx in enumerate(positions):
                if (i, j) in ((0, 0), (0, last), (last, 0)):
                    continue  # a finder is there
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self._set(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)
        self.draw_format(0)  # reserves the area; the real mask comes later
        self._draw_version()

    def draw_format(self, mask: int) -> None:
        data = _FORMAT_BITS[self.level] << 3 | mask
        remainder = data
        for _ in range(10):
            remainder = (remainder << 1) ^ ((remainder >> 9) * 0x537)
        bits = (data << 10 | remainder) ^ 0x5412

        def bit(index: int) -> bool:
            return (bits >> index) & 1 != 0

        size = self.size
        for index in range(6):
            self._set(8, index, bit(index))
        self._set(8, 7, bit(6))
        self._set(8, 8, bit(7))
        self._set(7, 8, bit(8))
        for index in range(9, 15):
            self._set(14 - index, 8, bit(index))
        for index in range(8):
            self._set(size - 1 - index, 8, bit(index))
        for index in range(8, 15):
            self._set(8, size - 15 + index, bit(index))
        self._set(8, size - 8, True)  # always dark

    def _draw_version(self) -> None:
        if self.version < 7:
            return
        remainder = self.version
        for _ in range(12):
            remainder = (remainder << 1) ^ ((remainder >> 11) * 0x1F25)
        bits = self.version << 12 | remainder
        for index in range(18):
            dark = (bits >> index) & 1 != 0
            a, b = self.size - 11 + index % 3, index // 3
            self._set(a, b, dark)
            self._set(b, a, dark)

    def place(self, codewords: list[int]) -> None:
        """Lay the codewords out in the zigzag the standard prescribes."""
        size = self.size
        index = 0
        total = len(codewords) * 8
        right = size - 1
        while right >= 1:
            if right == 6:  # the vertical timing pattern takes a column
                right = 5
            upward = (right + 1) & 2 == 0
            for step in range(size):
                y = size - 1 - step if upward else step
                for x in (right, right - 1):
                    if not self.fixed[y][x] and index < total:
                        self.dark[y][x] = (codewords[index >> 3] >> (7 - (index & 7))) & 1 != 0
                        index += 1
            right -= 2

    def apply_mask(self, mask: int) -> None:
        """XOR a mask over the data modules. Applying it twice undoes it."""
        test = _MASKS[mask]
        for y in range(self.size):
            for x in range(self.size):
                if not self.fixed[y][x] and test(x, y):
                    self.dark[y][x] = not self.dark[y][x]

    def penalty(self) -> int:
        size = self.size
        rows = self.dark
        columns = [[rows[y][x] for y in range(size)] for x in range(size)]
        score = 0
        for line in rows + columns:
            run = 1
            for position in range(1, size):  # runs of five or more
                if line[position] == line[position - 1]:
                    run += 1
                    if run == 5:
                        score += 3
                    elif run > 5:
                        score += 1
                else:
                    run = 1
            text = "".join("1" if module else "0" for module in line)
            # Patterns that look like a finder.
            score += 40 * (text.count("10111010000") + text.count("00001011101"))
        for y in range(size - 1):  # 2x2 blocks of one colour
            for x in range(size - 1):
                if rows[y][x] == rows[y][x + 1] == rows[y + 1][x] == rows[y + 1][x + 1]:
                    score += 3
        dark = sum(sum(row) for row in rows)
        total = size * size
        score += 10 * ((abs(dark * 20 - total * 10) + total - 1) // total - 1)
        return score


def matrix(text: str, level: str = "M") -> list[list[bool]]:
    """Encode text as a QR code. Returns rows of modules, True for dark."""
    if level not in _BLOCKS:
        raise QrError(f"unsupported error correction level {level!r}")
    payload = text.encode("utf-8")
    version = pick_version(len(payload), level)
    codewords = _with_error_correction(_data_codewords(payload, version, level), version, level)
    grid = _Matrix(version, level)
    grid.place(codewords)
    best_mask, best_score = 0, None
    for mask in range(8):
        grid.apply_mask(mask)
        grid.draw_format(mask)
        score = grid.penalty()
        if best_score is None or score < best_score:
            best_mask, best_score = mask, score
        grid.apply_mask(mask)  # undo
    grid.apply_mask(best_mask)
    grid.draw_format(best_mask)
    return grid.dark


def svg(text: str, *, level: str = "M", border: int = 4, title: str = "QR code") -> str:
    """An SVG image of the QR code for `text`.

    Always dark on white with the quiet zone the standard asks for, whatever
    the page's colours: scanners need that contrast.
    """
    modules = matrix(text, level)
    size = len(modules) + 2 * border
    path = "".join(
        f"M{x + border},{y + border}h1v1h-1z"
        for y, row in enumerate(modules)
        for x, dark in enumerate(row)
        if dark
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" role="img" '
        f'shape-rendering="crispEdges"><title>{title}</title>'
        f'<rect width="{size}" height="{size}" fill="#fff"/><path d="{path}" fill="#000"/></svg>'
    )
