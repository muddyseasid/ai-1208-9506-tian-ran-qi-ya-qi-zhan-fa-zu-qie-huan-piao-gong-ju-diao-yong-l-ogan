from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..utf8_line_stitcher.contracts import LineStitchIssue, StitchedLine


class IntakeBackpressureError(Exception):
    """Raised when a session or global intake queue exceeds bounded memory limits."""


class IntakeSessionError(Exception):
    """Raised for invalid, closed, or duplicate pipe intake session operations."""


@dataclass(frozen=True)
class IntakeConfig:
    max_session_buffer_bytes: int = 65536
    max_line_bytes: int = 16384
    max_global_pending_bytes: int = 524288
    max_active_sessions: int = 64
    allow_gb18030_fallback: bool = True
    strip_leading_bom: bool = True

    def validate(self) -> None:
        if self.max_session_buffer_bytes < 128:
            raise ValueError("max_session_buffer_bytes must be >= 128")
        if self.max_line_bytes < 64:
            raise ValueError("max_line_bytes must be >= 64")
        if self.max_global_pending_bytes < self.max_session_buffer_bytes:
            raise ValueError("max_global_pending_bytes must be >= max_session_buffer_bytes")
        if self.max_active_sessions < 1:
            raise ValueError("max_active_sessions must be >= 1")


@dataclass(frozen=True)
class PipeStreamBinding:
    session_id: str
    station_id: str
    pipe_segment: str
    matrix_version: str
    accepted_bytes: int
    staged_bytes: int
    stitcher_pending_bytes: int
    lines_emitted: int
    issues_seen: int
    closed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "station_id": self.station_id,
            "pipe_segment": self.pipe_segment,
            "matrix_version": self.matrix_version,
            "accepted_bytes": self.accepted_bytes,
            "staged_bytes": self.staged_bytes,
            "stitcher_pending_bytes": self.stitcher_pending_bytes,
            "lines_emitted": self.lines_emitted,
            "issues_seen": self.issues_seen,
            "closed": self.closed,
        }


@dataclass(frozen=True)
class IntakeChunkBatch:
    session_id: str
    station_id: str
    matrix_version: str
    lines: tuple[StitchedLine, ...] = field(default_factory=tuple)
    issues: tuple[LineStitchIssue, ...] = field(default_factory=tuple)
    accepted_bytes: int = 0
    pending_bytes: int = 0
    bom_detected: bool = False
