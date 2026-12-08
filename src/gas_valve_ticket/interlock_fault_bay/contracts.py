from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class FaultCategory(str, Enum):
    ENCODING = "ENCODING"
    LEXICAL = "LEXICAL"
    SEQUENCE_FSM = "SEQUENCE_FSM"
    INTERLOCK = "INTERLOCK"
    VERSION_DRIFT = "VERSION_DRIFT"
    COMMIT_CONFLICT = "COMMIT_CONFLICT"
    BACKPRESSURE = "BACKPRESSURE"


class RecoveryDirective(str, Enum):
    DROP_FRAME_CONTINUE = "DROP_FRAME_CONTINUE"
    RESYNC_NEXT_LINE = "RESYNC_NEXT_LINE"
    QUARANTINE_PENDING_AND_HALT_COMMITS = "QUARANTINE_PENDING_AND_HALT_COMMITS"
    RECORD_WARNING_CONTINUE = "RECORD_WARNING_CONTINUE"


@dataclass(frozen=True)
class QuarantinedFault:
    fault_id: int
    session_id: str
    station_id: str
    category: FaultCategory
    fault_code: str
    detail: str
    line_no: int
    byte_offset: int
    raw_excerpt: str
    matrix_version: str
    directive: RecoveryDirective

    def to_dict(self) -> dict[str, Any]:
        return {
            "fault_id": self.fault_id,
            "session_id": self.session_id,
            "station_id": self.station_id,
            "category": self.category.value,
            "fault_code": self.fault_code,
            "detail": self.detail,
            "line_no": self.line_no,
            "byte_offset": self.byte_offset,
            "raw_excerpt": self.raw_excerpt,
            "matrix_version": self.matrix_version,
            "directive": self.directive.value,
        }


@dataclass(frozen=True)
class SessionFaultSummary:
    session_id: str
    total_faults: int
    by_category: dict[str, int] = field(default_factory=dict)
    by_code: dict[str, int] = field(default_factory=dict)
    stream_usable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "total_faults": self.total_faults,
            "by_category": dict(self.by_category),
            "by_code": dict(self.by_code),
            "stream_usable": self.stream_usable,
        }
