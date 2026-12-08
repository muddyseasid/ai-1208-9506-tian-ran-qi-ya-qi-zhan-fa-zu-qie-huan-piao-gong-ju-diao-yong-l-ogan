from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class LexFaultCode(str, Enum):
    INVALID_JSON_SYNTAX = "INVALID_JSON_SYNTAX"
    UNCLOSED_STRING = "UNCLOSED_STRING"
    UNCLOSED_JSON_FRAME = "UNCLOSED_JSON_FRAME"
    TRUNCATED_EOF_FRAME = "TRUNCATED_EOF_FRAME"
    EXCESSIVE_NESTING = "EXCESSIVE_NESTING"
    STRING_TOO_LONG = "STRING_TOO_LONG"
    TOO_MANY_KEYS = "TOO_MANY_KEYS"
    INVALID_ESCAPE = "INVALID_ESCAPE"
    INVALID_NUMBER = "INVALID_NUMBER"
    NON_OBJECT_FRAME = "NON_OBJECT_FRAME"


@dataclass(frozen=True)
class LexerConfig:
    max_nesting_depth: int = 16
    max_string_chars: int = 8192
    max_keys_per_object: int = 64

    def validate(self) -> None:
        if self.max_nesting_depth < 1:
            raise ValueError("max_nesting_depth must be >= 1")
        if self.max_string_chars < 16:
            raise ValueError("max_string_chars must be >= 16")
        if self.max_keys_per_object < 1:
            raise ValueError("max_keys_per_object must be >= 1")


@dataclass(frozen=True)
class ParsedJsonFrame:
    line_no: int
    payload: dict[str, Any]
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    field_spans: dict[str, tuple[int, int]] = field(default_factory=dict)
    max_depth_seen: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_no": self.line_no,
            "payload": dict(self.payload),
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "field_spans": {k: list(v) for k, v in self.field_spans.items()},
            "max_depth_seen": self.max_depth_seen,
        }


@dataclass(frozen=True)
class LexFaultEvent:
    code: LexFaultCode
    line_no: int
    char_offset: int
    byte_offset: int
    detail: str
    raw_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "line_no": self.line_no,
            "char_offset": self.char_offset,
            "byte_offset": self.byte_offset,
            "detail": self.detail,
            "raw_excerpt": self.raw_excerpt,
        }
