from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class StitchIssueCode(str, Enum):
    INVALID_UTF8_SEQUENCE = "INVALID_UTF8_SEQUENCE"
    GB18030_FALLBACK_USED = "GB18030_FALLBACK_USED"
    INCOMPLETE_UTF8_EOF = "INCOMPLETE_UTF8_EOF"
    TRUNCATED_EOF_LINE = "TRUNCATED_EOF_LINE"
    LINE_TOO_LONG = "LINE_TOO_LONG"


@dataclass(frozen=True)
class StitchConfig:
    max_line_bytes: int = 16384
    allow_gb18030_fallback: bool = True
    strip_leading_bom: bool = True

    def validate(self) -> None:
        if self.max_line_bytes < 64:
            raise ValueError("max_line_bytes must be >= 64")


@dataclass(frozen=True)
class StitchedLine:
    line_no: int
    text: str
    byte_start: int
    byte_end: int
    char_start: int
    char_end: int
    encoding_used: str
    terminated_by_newline: bool
    bom_stripped: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_no": self.line_no,
            "text": self.text,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "encoding_used": self.encoding_used,
            "terminated_by_newline": self.terminated_by_newline,
            "bom_stripped": self.bom_stripped,
        }


@dataclass(frozen=True)
class LineStitchIssue:
    code: StitchIssueCode
    line_no: int
    byte_offset: int
    detail: str
    raw_hex: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "line_no": self.line_no,
            "byte_offset": self.byte_offset,
            "detail": self.detail,
            "raw_hex": self.raw_hex,
        }


@dataclass(frozen=True)
class StitchOutcome:
    lines: tuple[StitchedLine, ...] = field(default_factory=tuple)
    issues: tuple[LineStitchIssue, ...] = field(default_factory=tuple)
    pending_bytes: int = 0
    bom_detected: bool = False
