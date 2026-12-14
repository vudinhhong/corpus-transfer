"""Conversion between offset units.

The internal unit is the Unicode code point.  External tools differ:
Java/UIMA and JavaScript count UTF-16 code units, some tools count UTF-8 bytes.
The converters below are exact and raise :class:`OffsetError` when an external
offset falls inside a surrogate pair or a multi-byte sequence.
"""

from __future__ import annotations

from bisect import bisect_left
from typing import Literal

OffsetUnit = Literal["codepoint", "utf16", "utf8"]
UNITS: tuple[str, ...] = ("codepoint", "utf16", "utf8")


class OffsetError(ValueError):
    pass


def _unit_len(ch: str, unit: OffsetUnit) -> int:
    if unit == "codepoint":
        return 1
    if unit == "utf16":
        return 2 if ord(ch) > 0xFFFF else 1
    return len(ch.encode("utf-8"))


class OffsetConverter:
    """Converts offsets for a given text between code points and another unit."""

    def __init__(self, text: str, unit: OffsetUnit = "codepoint") -> None:
        if unit not in UNITS:
            raise ValueError(f"unknown offset unit {unit!r}")
        self.text = text
        self.unit = unit
        self._trivial = unit == "codepoint" or (unit == "utf16" and all(ord(c) <= 0xFFFF for c in text)) or (
            unit == "utf8" and text.isascii()
        )
        self._prefix: list[int] | None = None

    def _build(self) -> list[int]:
        if self._prefix is None:
            prefix = [0]
            acc = 0
            for ch in self.text:
                acc += _unit_len(ch, self.unit)
                prefix.append(acc)
            self._prefix = prefix
        return self._prefix

    @property
    def length(self) -> int:
        return len(self.text) if self._trivial else self._build()[-1]

    def to_codepoint(self, offset: int) -> int:
        if self._trivial:
            return offset
        prefix = self._build()
        i = bisect_left(prefix, offset)
        if i >= len(prefix) or prefix[i] != offset:
            raise OffsetError(f"{self.unit} offset {offset} does not fall on a character boundary")
        return i

    def from_codepoint(self, offset: int) -> int:
        if self._trivial:
            return offset
        prefix = self._build()
        if not 0 <= offset < len(prefix):
            raise OffsetError(f"code point offset {offset} out of range")
        return prefix[offset]


def has_non_bmp(text: str) -> bool:
    return any(ord(c) > 0xFFFF for c in text)
