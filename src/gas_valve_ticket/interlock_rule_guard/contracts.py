from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class InterlockViolationCode(str, Enum):
    UNKNOWN_VALVE = "UNKNOWN_VALVE"
    MATRIX_VERSION_MISMATCH = "MATRIX_VERSION_MISMATCH"
    PRESSURE_OUT_OF_RANGE = "PRESSURE_OUT_OF_RANGE"
    DIFF_PRESSURE_EXCEEDED = "DIFF_PRESSURE_EXCEEDED"
    BYPASS_NOT_OPEN = "BYPASS_NOT_OPEN"
    VENT_ISOLATION_BREACH = "VENT_ISOLATION_BREACH"
    VENT_PRESSURE_TOO_HIGH = "VENT_PRESSURE_TOO_HIGH"
    VALVE_LOCKED = "VALVE_LOCKED"
    INVALID_TARGET_POSITION = "INVALID_TARGET_POSITION"
    MISSING_REQUIRED_FIELD = "MISSING_REQUIRED_FIELD"


@dataclass(frozen=True)
class InterlockCheckRequest:
    station_id: str
    matrix_version: str
    tool: str
    valve_id: str | None = None
    target_pos: str | None = None
    upstream_mpa: float | None = None
    downstream_mpa: float | None = None
    leak_ppm: float | None = None
    operator: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "matrix_version": self.matrix_version,
            "tool": self.tool,
            "valve_id": self.valve_id,
            "target_pos": self.target_pos,
            "upstream_mpa": self.upstream_mpa,
            "downstream_mpa": self.downstream_mpa,
            "leak_ppm": self.leak_ppm,
            "operator": self.operator,
        }


@dataclass(frozen=True)
class InterlockRuleResult:
    allowed: bool
    violation_code: InterlockViolationCode | None
    reason: str
    matrix_version: str
    evaluated_diff_mpa: float | None = None
    checked_rules: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "violation_code": self.violation_code.value if self.violation_code else None,
            "reason": self.reason,
            "matrix_version": self.matrix_version,
            "evaluated_diff_mpa": self.evaluated_diff_mpa,
            "checked_rules": list(self.checked_rules),
        }
