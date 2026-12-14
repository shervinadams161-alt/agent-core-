"""Chunkers produce character offsets into parsed text, not original bytes."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FixedWindowChunker:
    size: int = 1000
    overlap: int = 100

    def __post_init__(self):
        if not isinstance(self.size, int) or isinstance(self.size, bool) or not 1 <= self.size <= 20000 or not isinstance(self.overlap, int) or isinstance(self.overlap, bool) or not 0 <= self.overlap < self.size: raise ValueError('invalid chunk sizes')

    def split(self, text: str) -> list[tuple[int, int]]:
        result = []; start = 0
        while start < len(text):
            end = min(start + self.size, len(text)); result.append((start, end))
            if end == len(text): break
            start = end - self.overlap
        return result


@dataclass(frozen=True)
class ParagraphChunker:
    size: int = 1000

    def __post_init__(self):
        if not isinstance(self.size, int) or isinstance(self.size, bool) or not 1 <= self.size <= 20000: raise ValueError('invalid chunk size')

    def split(self, text: str) -> list[tuple[int, int]]:
        result = []; start = 0
        while start < len(text):
            end = min(start + self.size, len(text))
            if end < len(text):
                boundary = text.rfind('\n\n', start + 1, end)
                if boundary >= 0: end = boundary + 2
            result.append((start, end)); start = end
        return result
