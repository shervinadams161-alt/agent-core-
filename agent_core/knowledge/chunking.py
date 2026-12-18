"""Chunkers produce character offsets into parsed text, not original bytes."""

from __future__ import annotations

from dataclasses import dataclass


def _size(value: object, name: str, *, maximum: int = 20_000) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"invalid {name}")
    return value


@dataclass(frozen=True, slots=True)
class FixedWindowChunker:
    size: int = 1000
    overlap: int = 100

    def __post_init__(self) -> None:
        _size(self.size, "chunk size")
        if (
            isinstance(self.overlap, bool)
            or not isinstance(self.overlap, int)
            or not 0 <= self.overlap < self.size
        ):
            raise ValueError("invalid chunk overlap")

    def split(self, text: str) -> list[tuple[int, int]]:
        result: list[tuple[int, int]] = []
        start = 0
        while start < len(text):
            end = min(start + self.size, len(text))
            result.append((start, end))
            if end == len(text):
                break
            start = end - self.overlap
        return result


@dataclass(frozen=True, slots=True)
class ParagraphChunker:
    size: int = 1000

    def __post_init__(self) -> None:
        _size(self.size, "chunk size")

    def split(self, text: str) -> list[tuple[int, int]]:
        result: list[tuple[int, int]] = []
        start = 0
        while start < len(text):
            end = min(start + self.size, len(text))
            if end < len(text):
                boundary = text.rfind("\n\n", start + 1, end)
                if boundary >= 0:
                    end = boundary + 2
            result.append((start, end))
            start = end
        return result
