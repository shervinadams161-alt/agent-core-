"""Deterministic built-in parsers and a host-controlled parser registry."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Mapping
from typing import Any

from ._json import dump_json, json_bytes, loads_strict
from .models import ParsedDocument, Parser


def _text(data: bytes) -> str:
    if not isinstance(data, bytes):
        raise ValueError("document must be bytes")
    try:
        text = data.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("document is not valid UTF-8") from exc
    if "\x00" in text:
        raise ValueError("NUL byte in document")
    if not text.strip():
        raise ValueError("empty document")
    return text


class TextParser:
    def parse(self, data: bytes) -> ParsedDocument:
        return ParsedDocument(_text(data))


class MarkdownParser:
    def parse(self, data: bytes) -> ParsedDocument:
        text = _text(data)
        headings = re.findall(r"(?m)^#{1,6}[ \t]+([^\n\r]+)", text)
        return ParsedDocument(
            text,
            {
                "title": headings[0].strip() if headings else None,
                "headings": [heading.strip() for heading in headings[:100]],
            },
        )


class JSONParser:
    def parse(self, data: bytes) -> ParsedDocument:
        text = _text(data)
        try:
            value = loads_strict(text)
            normalized = json.dumps(
                value,
                ensure_ascii=True,
                sort_keys=True,
                indent=2,
                allow_nan=False,
            )
            json_bytes(value)
        except (ValueError, TypeError, RecursionError) as exc:
            raise ValueError("malformed JSON document") from exc
        metadata: dict[str, Any] = {"top_level_type": type(value).__name__}
        if isinstance(value, dict):
            metadata["keys"] = sorted(value)[:100]
            if isinstance(value.get("title"), str):
                metadata["title"] = value["title"][:500]
        return ParsedDocument(normalized, metadata)


class CSVParser:
    def parse(self, data: bytes) -> ParsedDocument:
        text = _text(data)
        try:
            reader = csv.reader(io.StringIO(text, newline=""), strict=True)
            header = next(reader)
            if (
                not header
                or len(header) > 1000
                or any(not heading.strip() for heading in header)
                or len(set(header)) != len(header)
            ):
                raise ValueError("invalid CSV headers")
            rows = 0
            for row in reader:
                if len(row) != len(header):
                    raise ValueError("inconsistent CSV row")
                rows += 1
                if rows > 1_000_000:
                    raise ValueError("CSV document has too many rows")
            return ParsedDocument(text, {"columns": header[:100], "row_count": rows})
        except (csv.Error, StopIteration) as exc:
            raise ValueError("malformed CSV document") from exc


class ParserRegistry:
    def __init__(self, parsers: Mapping[str, Parser] | None = None) -> None:
        self._parsers: dict[str, Parser] = (
            dict(parsers)
            if parsers is not None
            else {
                "text": TextParser(),
                "markdown": MarkdownParser(),
                "json": JSONParser(),
                "csv": CSVParser(),
            }
        )

    def register(self, format: str, parser: Parser) -> None:
        if (
            not isinstance(format, str)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", format)
            or not callable(getattr(parser, "parse", None))
        ):
            raise ValueError("invalid parser")
        if format in self._parsers:
            raise ValueError("parser already registered")
        self._parsers[format] = parser

    def parse(self, format: str, data: bytes) -> ParsedDocument:
        parser = self._parsers.get(format)
        if parser is None:
            raise ValueError("unsupported document format")
        try:
            parsed = parser.parse(data)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise
        if (
            not isinstance(parsed, ParsedDocument)
            or not isinstance(parsed.text, str)
            or not parsed.text.strip()
            or "\x00" in parsed.text
            or not isinstance(parsed.metadata, dict)
        ):
            raise ValueError("parser returned invalid document")
        try:
            json_bytes(parsed.metadata)
        except ValueError as exc:
            raise ValueError("parser metadata is not strict JSON") from exc
        # Detach mutable parser data from the caller's in-flight object.
        return ParsedDocument(parsed.text, json.loads(dump_json(parsed.metadata)))
