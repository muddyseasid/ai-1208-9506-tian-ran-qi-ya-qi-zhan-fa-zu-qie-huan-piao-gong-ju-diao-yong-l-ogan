from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..interlock_fault_bay.contracts import QuarantinedFault


class ReleaseLane(str, Enum):
    EARLY_INSPECTION = "EARLY_INSPECTION"
    INTERLOCK_COMMITTED = "INTERLOCK_COMMITTED"
    BUFFERED_PENDING = "BUFFERED_PENDING"
    QUARANTINED = "QUARANTINED"


class ReleaseDecision(str, Enum):
    EMITTED = "EMITTED"
    BUFFERED = "BUFFERED"
    COMMITTED = "COMMITTED"
    DEDUPLICATED = "DEDUPLICATED"
    REJECTED = "REJECTED"


@dataclass(frozen=True)
class ReleasedStepEvent:
    session_id: str
    step_id: str
    stage: str
    tool: str
    station_id: str
    station_name: str
    valve_id: str | None
    target_pos: str | None
    lane: ReleaseLane
    decision: ReleaseDecision
    matrix_version: str
    state_revision: int | None
    deduplicated: bool
    line_no: int
    byte_start: int
    byte_end: int
    char_start: int
    char_end: int
    field_spans: dict[str, tuple[int, int]] = field(default_factory=dict)
    checked_rules: tuple[str, ...] = field(default_factory=tuple)
    evaluated_diff_mpa: float | None = None
    remark: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "step_id": self.step_id,
            "stage": self.stage,
            "tool": self.tool,
            "station_id": self.station_id,
            "station_name": self.station_name,
            "valve_id": self.valve_id,
            "target_pos": self.target_pos,
            "lane": self.lane.value,
            "decision": self.decision.value,
            "matrix_version": self.matrix_version,
            "state_revision": self.state_revision,
            "deduplicated": self.deduplicated,
            "line_no": self.line_no,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "field_spans": {k: list(v) for k, v in self.field_spans.items()},
            "checked_rules": list(self.checked_rules),
            "evaluated_diff_mpa": self.evaluated_diff_mpa,
            "remark": self.remark,
        }


@dataclass(frozen=True)
class StepReleaseOutcome:
    events: tuple[ReleasedStepEvent, ...] = field(default_factory=tuple)
    faults: tuple[QuarantinedFault, ...] = field(default_factory=tuple)
    buffered_count: int = 0
