from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class TicketStage(str, Enum):
    INIT = "INIT"
    PREPARE = "PREPARE"
    DEPRESSURIZE = "DEPRESSURIZE"
    SWITCH = "SWITCH"
    VERIFY = "VERIFY"
    CLOSED = "CLOSED"


class FsmRejectionCode(str, Enum):
    MISSING_REQUIRED_FIELDS = "MISSING_REQUIRED_FIELDS"
    UNKNOWN_STAGE = "UNKNOWN_STAGE"
    UNKNOWN_TOOL = "UNKNOWN_TOOL"
    ILLEGAL_STAGE_TRANSITION = "ILLEGAL_STAGE_TRANSITION"
    STAGE_TOOL_MISMATCH = "STAGE_TOOL_MISMATCH"
    REPEATED_TOOL_LOOP = "REPEATED_TOOL_LOOP"
    STAGE_STEP_LIMIT_EXCEEDED = "STAGE_STEP_LIMIT_EXCEEDED"
    TICKET_ALREADY_CLOSED = "TICKET_ALREADY_CLOSED"
    MATRIX_VERSION_STALE = "MATRIX_VERSION_STALE"
    UNCLOSED_STAGE_AT_EOF = "UNCLOSED_STAGE_AT_EOF"


@dataclass(frozen=True)
class FsmConfig:
    max_steps_per_stage: int = 24
    max_repeat_same_tool: int = 4

    def validate(self) -> None:
        if self.max_steps_per_stage < 1:
            raise ValueError("max_steps_per_stage must be >= 1")
        if self.max_repeat_same_tool < 1:
            raise ValueError("max_repeat_same_tool must be >= 1")


@dataclass(frozen=True)
class SwitchingStepIntent:
    session_id: str
    step_id: str
    stage: TicketStage
    tool: str
    station_id: str
    station_name: str
    valve_id: str | None
    target_pos: str | None
    upstream_mpa: float | None
    downstream_mpa: float | None
    leak_ppm: float | None
    operator: str | None
    remark: str | None
    idempotency_key: str
    line_no: int
    byte_start: int
    byte_end: int
    char_start: int
    char_end: int
    field_spans: dict[str, tuple[int, int]] = field(default_factory=dict)
    raw_payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "step_id": self.step_id,
            "stage": self.stage.value,
            "tool": self.tool,
            "station_id": self.station_id,
            "station_name": self.station_name,
            "valve_id": self.valve_id,
            "target_pos": self.target_pos,
            "upstream_mpa": self.upstream_mpa,
            "downstream_mpa": self.downstream_mpa,
            "leak_ppm": self.leak_ppm,
            "operator": self.operator,
            "remark": self.remark,
            "idempotency_key": self.idempotency_key,
            "line_no": self.line_no,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "field_spans": {k: list(v) for k, v in self.field_spans.items()},
        }


@dataclass(frozen=True)
class FsmTransitionResult:
    accepted: bool
    previous_stage: TicketStage
    next_stage: TicketStage
    intent: SwitchingStepIntent | None
    rejection_code: FsmRejectionCode | None = None
    reason: str = ""
