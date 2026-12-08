from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ValvePosition(str, Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    PARTIAL = "PARTIAL"
    LOCKED_CLOSED = "LOCKED_CLOSED"
    LOCKED_OPEN = "LOCKED_OPEN"

    @classmethod
    def normalize(cls, raw: str) -> "ValvePosition":
        token = raw.strip().upper()
        try:
            return cls(token)
        except ValueError as exc:
            raise ValueError(f"unsupported valve position: {raw!r}") from exc


class SessionStatus(str, Enum):
    ACTIVE = "ACTIVE"
    SIGNED_OFF = "SIGNED_OFF"
    STALE_INVALIDATED = "STALE_INVALIDATED"
    ABORTED = "ABORTED"


class LedgerError(Exception):
    """Base error for station ticket WAL storage."""


class OptimisticLockError(LedgerError):
    """Raised when a valve commit targets a stale revision or outdated interlock version."""


class MatrixNotFoundError(LedgerError):
    """Raised when the requested station or interlock matrix version does not exist."""


class SessionNotFoundError(LedgerError):
    """Raised when a switching ticket session record cannot be located."""


@dataclass(frozen=True)
class InterlockMatrixVersion:
    station_id: str
    version_id: str
    revision_seq: int
    max_diff_pressure_mpa: float
    min_pipe_pressure_mpa: float
    max_pipe_pressure_mpa: float
    vent_max_upstream_mpa: float
    bypass_pairs: dict[str, str]
    vent_isolation_map: dict[str, list[str]]
    allowed_valves: tuple[str, ...]
    is_active: bool = True
    parent_version_id: str | None = None
    created_at: float = 0.0

    def validate(self) -> None:
        if not self.station_id or not self.version_id:
            raise ValueError("station_id and version_id must be non-empty")
        if self.max_diff_pressure_mpa <= 0.0:
            raise ValueError("max_diff_pressure_mpa must be positive")
        if self.min_pipe_pressure_mpa < 0.0 or self.max_pipe_pressure_mpa <= self.min_pipe_pressure_mpa:
            raise ValueError("invalid pipeline pressure envelope")
        if not self.allowed_valves:
            raise ValueError("allowed_valves must contain at least one valve")

    def to_config_dict(self) -> dict[str, Any]:
        return {
            "max_diff_pressure_mpa": self.max_diff_pressure_mpa,
            "min_pipe_pressure_mpa": self.min_pipe_pressure_mpa,
            "max_pipe_pressure_mpa": self.max_pipe_pressure_mpa,
            "vent_max_upstream_mpa": self.vent_max_upstream_mpa,
            "bypass_pairs": dict(self.bypass_pairs),
            "vent_isolation_map": {k: list(v) for k, v in self.vent_isolation_map.items()},
            "allowed_valves": list(self.allowed_valves),
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.to_config_dict()
        data.update(
            {
                "station_id": self.station_id,
                "version_id": self.version_id,
                "revision_seq": self.revision_seq,
                "is_active": self.is_active,
                "parent_version_id": self.parent_version_id,
                "created_at": self.created_at,
            }
        )
        return data


@dataclass(frozen=True)
class ValveSnapshot:
    station_id: str
    valve_positions: dict[str, str]
    state_revision: int
    active_matrix_version: str
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "valve_positions": dict(self.valve_positions),
            "state_revision": self.state_revision,
            "active_matrix_version": self.active_matrix_version,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class TicketSessionRecord:
    session_id: str
    station_id: str
    pipe_segment: str
    matrix_version: str
    status: SessionStatus
    last_stage: str
    consumed_bytes: int
    committed_steps: int
    quarantined_faults: int
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "station_id": self.station_id,
            "pipe_segment": self.pipe_segment,
            "matrix_version": self.matrix_version,
            "status": self.status.value,
            "last_stage": self.last_stage,
            "consumed_bytes": self.consumed_bytes,
            "committed_steps": self.committed_steps,
            "quarantined_faults": self.quarantined_faults,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class StepCommitReceipt:
    session_id: str
    step_id: str
    idempotency_key: str
    tool: str
    valve_id: str | None
    target_pos: str | None
    matrix_version: str
    state_revision: int
    deduplicated: bool
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "step_id": self.step_id,
            "idempotency_key": self.idempotency_key,
            "tool": self.tool,
            "valve_id": self.valve_id,
            "target_pos": self.target_pos,
            "matrix_version": self.matrix_version,
            "state_revision": self.state_revision,
            "deduplicated": self.deduplicated,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class QuarantineAuditEntry:
    fault_id: int
    session_id: str
    station_id: str
    fault_code: str
    detail: str
    line_no: int
    byte_offset: int
    raw_excerpt: str
    matrix_version: str
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "fault_id": self.fault_id,
            "session_id": self.session_id,
            "station_id": self.station_id,
            "fault_code": self.fault_code,
            "detail": self.detail,
            "line_no": self.line_no,
            "byte_offset": self.byte_offset,
            "raw_excerpt": self.raw_excerpt,
            "matrix_version": self.matrix_version,
            "created_at": self.created_at,
        }
