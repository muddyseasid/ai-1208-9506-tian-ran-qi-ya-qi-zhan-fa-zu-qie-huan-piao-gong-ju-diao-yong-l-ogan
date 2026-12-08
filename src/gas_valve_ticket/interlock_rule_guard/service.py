from __future__ import annotations

import math

from ..station_ticket_ledger.contracts import InterlockMatrixVersion, ValvePosition, ValveSnapshot
from ..station_ticket_ledger.service import StationTicketLedger
from .contracts import (
    InterlockCheckRequest,
    InterlockRuleResult,
    InterlockViolationCode,
)

READONLY_TOOLS = frozenset({"inspect_pressure", "read_valve_pos", "check_seal_sensor", "station_memo"})
VALVE_MUTATING_TOOLS = frozenset(
    {
        "open_bypass",
        "close_bypass",
        "equalize_pressure",
        "vent_segment",
        "open_main_valve",
        "close_main_valve",
        "lock_valve_group",
    }
)


class InterlockRuleGuard:
    """Evaluates bypass-main interlocks, pipeline pressure bounds, and matrix versions."""

    def __init__(self, ledger: StationTicketLedger) -> None:
        self._ledger = ledger

    def _is_finite_number(self, value: float | None) -> bool:
        return value is not None and isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    def _check_pressure_envelope(
        self,
        req: InterlockCheckRequest,
        matrix: InterlockMatrixVersion,
        checked: list[str],
    ) -> InterlockRuleResult | None:
        checked.append("pressure_envelope")
        is_vent = req.tool == "vent_segment"
        for label, reading in (("upstream_mpa", req.upstream_mpa), ("downstream_mpa", req.downstream_mpa)):
            if reading is None:
                continue
            if not self._is_finite_number(reading):
                return InterlockRuleResult(
                    allowed=False,
                    violation_code=InterlockViolationCode.PRESSURE_OUT_OF_RANGE,
                    reason=f"{label} is not a finite pressure reading",
                    matrix_version=matrix.version_id,
                    checked_rules=tuple(checked),
                )
            lower = 0.0 if is_vent else matrix.min_pipe_pressure_mpa
            if reading < lower - 1e-9 or reading > matrix.max_pipe_pressure_mpa + 1e-9:
                return InterlockRuleResult(
                    allowed=False,
                    violation_code=InterlockViolationCode.PRESSURE_OUT_OF_RANGE,
                    reason=(
                        f"{label}={reading:.3f} MPa outside allowed range "
                        f"[{lower:.2f}, {matrix.max_pipe_pressure_mpa:.2f}] MPa"
                    ),
                    matrix_version=matrix.version_id,
                    checked_rules=tuple(checked),
                )
        return None

    def evaluate(
        self,
        req: InterlockCheckRequest,
        snapshot: ValveSnapshot | None = None,
        matrix: InterlockMatrixVersion | None = None,
    ) -> InterlockRuleResult:
        checked: list[str] = ["matrix_version_match"]
        active_matrix = matrix or self._ledger.get_active_matrix(req.station_id)
        if req.matrix_version != active_matrix.version_id:
            return InterlockRuleResult(
                allowed=False,
                violation_code=InterlockViolationCode.MATRIX_VERSION_MISMATCH,
                reason=(
                    f"session bound to matrix {req.matrix_version}, "
                    f"but active station matrix is {active_matrix.version_id}"
                ),
                matrix_version=active_matrix.version_id,
                checked_rules=tuple(checked),
            )

        snap = snapshot or self._ledger.get_valve_snapshot(req.station_id)
        if req.valve_id is not None:
            checked.append("valve_whitelist")
            if req.valve_id not in active_matrix.allowed_valves:
                return InterlockRuleResult(
                    allowed=False,
                    violation_code=InterlockViolationCode.UNKNOWN_VALVE,
                    reason=f"valve {req.valve_id} is not authorized in matrix {active_matrix.version_id}",
                    matrix_version=active_matrix.version_id,
                    checked_rules=tuple(checked),
                )
        elif req.tool in VALVE_MUTATING_TOOLS:
            return InterlockRuleResult(
                allowed=False,
                violation_code=InterlockViolationCode.MISSING_REQUIRED_FIELD,
                reason=f"tool {req.tool} requires a target valve_id",
                matrix_version=active_matrix.version_id,
                checked_rules=tuple(checked),
            )

        env_err = self._check_pressure_envelope(req, active_matrix, checked)
        if env_err is not None:
            return env_err

        diff_mpa: float | None = None
        if req.upstream_mpa is not None and req.downstream_mpa is not None:
            diff_mpa = round(abs(req.upstream_mpa - req.downstream_mpa), 6)

        if req.tool in READONLY_TOOLS:
            return InterlockRuleResult(
                allowed=True,
                violation_code=None,
                reason="read-only inspection permitted",
                matrix_version=active_matrix.version_id,
                evaluated_diff_mpa=diff_mpa,
                checked_rules=tuple(checked),
            )

        if req.valve_id is not None:
            checked.append("valve_lock_status")
            cur_pos = snap.valve_positions.get(req.valve_id, ValvePosition.CLOSED.value)
            if cur_pos in (ValvePosition.LOCKED_CLOSED.value, ValvePosition.LOCKED_OPEN.value):
                return InterlockRuleResult(
                    allowed=False,
                    violation_code=InterlockViolationCode.VALVE_LOCKED,
                    reason=f"valve {req.valve_id} is locked in state {cur_pos}",
                    matrix_version=active_matrix.version_id,
                    evaluated_diff_mpa=diff_mpa,
                    checked_rules=tuple(checked),
                )

        if req.target_pos is not None:
            checked.append("target_position_enum")
            try:
                ValvePosition.normalize(req.target_pos)
            except ValueError:
                return InterlockRuleResult(
                    allowed=False,
                    violation_code=InterlockViolationCode.INVALID_TARGET_POSITION,
                    reason=f"invalid target_pos {req.target_pos!r}",
                    matrix_version=active_matrix.version_id,
                    evaluated_diff_mpa=diff_mpa,
                    checked_rules=tuple(checked),
                )

        if req.tool == "open_main_valve":
            return self._check_open_main_valve(req, active_matrix, snap, diff_mpa, checked)
        if req.tool == "equalize_pressure":
            return self._check_equalize_pressure(req, active_matrix, snap, diff_mpa, checked)
        if req.tool == "vent_segment":
            return self._check_vent_segment(req, active_matrix, snap, diff_mpa, checked)
        if req.tool == "lock_valve_group":
            checked.append("lock_target_validation")
            if req.target_pos not in (ValvePosition.LOCKED_OPEN.value, ValvePosition.LOCKED_CLOSED.value):
                return InterlockRuleResult(
                    allowed=False,
                    violation_code=InterlockViolationCode.INVALID_TARGET_POSITION,
                    reason="lock_valve_group requires target_pos LOCKED_OPEN or LOCKED_CLOSED",
                    matrix_version=active_matrix.version_id,
                    evaluated_diff_mpa=diff_mpa,
                    checked_rules=tuple(checked),
                )
        if req.tool == "sign_off_ticket":
            checked.append("operator_signoff")
            if not req.operator or not req.operator.strip():
                return InterlockRuleResult(
                    allowed=False,
                    violation_code=InterlockViolationCode.MISSING_REQUIRED_FIELD,
                    reason="sign_off_ticket requires non-empty operator name",
                    matrix_version=active_matrix.version_id,
                    evaluated_diff_mpa=diff_mpa,
                    checked_rules=tuple(checked),
                )

        return InterlockRuleResult(
            allowed=True,
            violation_code=None,
            reason=f"interlock verification passed for {req.tool}",
            matrix_version=active_matrix.version_id,
            evaluated_diff_mpa=diff_mpa,
            checked_rules=tuple(checked),
        )

    def _check_open_main_valve(
        self,
        req: InterlockCheckRequest,
        matrix: InterlockMatrixVersion,
        snap: ValveSnapshot,
        diff_mpa: float | None,
        checked: list[str],
    ) -> InterlockRuleResult:
        assert req.valve_id is not None
        checked.append("bypass_before_main")
        paired_bypass = matrix.bypass_pairs.get(req.valve_id)
        if paired_bypass is not None:
            bypass_state = snap.valve_positions.get(paired_bypass, ValvePosition.CLOSED.value)
            if bypass_state not in (ValvePosition.OPEN.value, ValvePosition.LOCKED_OPEN.value):
                return InterlockRuleResult(
                    allowed=False,
                    violation_code=InterlockViolationCode.BYPASS_NOT_OPEN,
                    reason=(
                        f"main valve {req.valve_id} requires paired bypass {paired_bypass} "
                        f"to be OPEN first (currently {bypass_state})"
                    ),
                    matrix_version=matrix.version_id,
                    evaluated_diff_mpa=diff_mpa,
                    checked_rules=tuple(checked),
                )
        checked.append("diff_pressure_limit")
        if diff_mpa is None:
            return InterlockRuleResult(
                allowed=False,
                violation_code=InterlockViolationCode.MISSING_REQUIRED_FIELD,
                reason=f"open_main_valve on {req.valve_id} requires upstream_mpa and downstream_mpa",
                matrix_version=matrix.version_id,
                checked_rules=tuple(checked),
            )
        if diff_mpa > matrix.max_diff_pressure_mpa + 1e-9:
            return InterlockRuleResult(
                allowed=False,
                violation_code=InterlockViolationCode.DIFF_PRESSURE_EXCEEDED,
                reason=(
                    f"differential pressure {diff_mpa:.3f} MPa exceeds matrix limit "
                    f"{matrix.max_diff_pressure_mpa:.3f} MPa for {req.valve_id}"
                ),
                matrix_version=matrix.version_id,
                evaluated_diff_mpa=diff_mpa,
                checked_rules=tuple(checked),
            )
        return InterlockRuleResult(
            allowed=True,
            violation_code=None,
            reason=f"main valve {req.valve_id} cleared with diff={diff_mpa:.3f} MPa",
            matrix_version=matrix.version_id,
            evaluated_diff_mpa=diff_mpa,
            checked_rules=tuple(checked),
        )

    def _check_equalize_pressure(
        self,
        req: InterlockCheckRequest,
        matrix: InterlockMatrixVersion,
        snap: ValveSnapshot,
        diff_mpa: float | None,
        checked: list[str],
    ) -> InterlockRuleResult:
        assert req.valve_id is not None
        checked.append("equalize_bypass_open")
        cur_state = snap.valve_positions.get(req.valve_id, ValvePosition.CLOSED.value)
        if cur_state not in (ValvePosition.OPEN.value, ValvePosition.LOCKED_OPEN.value):
            return InterlockRuleResult(
                allowed=False,
                violation_code=InterlockViolationCode.BYPASS_NOT_OPEN,
                reason=f"equalize_pressure requires bypass valve {req.valve_id} to be OPEN (currently {cur_state})",
                matrix_version=matrix.version_id,
                evaluated_diff_mpa=diff_mpa,
                checked_rules=tuple(checked),
            )
        checked.append("equalize_diff_target")
        if diff_mpa is None:
            return InterlockRuleResult(
                allowed=False,
                violation_code=InterlockViolationCode.MISSING_REQUIRED_FIELD,
                reason="equalize_pressure requires upstream_mpa and downstream_mpa readings",
                matrix_version=matrix.version_id,
                checked_rules=tuple(checked),
            )
        if diff_mpa > matrix.max_diff_pressure_mpa + 1e-9:
            return InterlockRuleResult(
                allowed=False,
                violation_code=InterlockViolationCode.DIFF_PRESSURE_EXCEEDED,
                reason=(
                    f"post-equalization differential {diff_mpa:.3f} MPa still exceeds "
                    f"{matrix.max_diff_pressure_mpa:.3f} MPa"
                ),
                matrix_version=matrix.version_id,
                evaluated_diff_mpa=diff_mpa,
                checked_rules=tuple(checked),
            )
        return InterlockRuleResult(
            allowed=True,
            violation_code=None,
            reason=f"pressure equalized across {req.valve_id} (diff={diff_mpa:.3f} MPa)",
            matrix_version=matrix.version_id,
            evaluated_diff_mpa=diff_mpa,
            checked_rules=tuple(checked),
        )

    def _check_vent_segment(
        self,
        req: InterlockCheckRequest,
        matrix: InterlockMatrixVersion,
        snap: ValveSnapshot,
        diff_mpa: float | None,
        checked: list[str],
    ) -> InterlockRuleResult:
        assert req.valve_id is not None
        checked.append("vent_isolation_closed")
        required_closed = matrix.vent_isolation_map.get(req.valve_id, [])
        open_blockers = [
            vid
            for vid in required_closed
            if snap.valve_positions.get(vid, ValvePosition.CLOSED.value)
            not in (ValvePosition.CLOSED.value, ValvePosition.LOCKED_CLOSED.value)
        ]
        if open_blockers:
            return InterlockRuleResult(
                allowed=False,
                violation_code=InterlockViolationCode.VENT_ISOLATION_BREACH,
                reason=(
                    f"cannot open vent {req.valve_id} while isolation valves are not closed: "
                    f"{', '.join(open_blockers)}"
                ),
                matrix_version=matrix.version_id,
                evaluated_diff_mpa=diff_mpa,
                checked_rules=tuple(checked),
            )
        checked.append("vent_residual_pressure")
        if req.upstream_mpa is not None and req.upstream_mpa > matrix.vent_max_upstream_mpa + 1e-9:
            return InterlockRuleResult(
                allowed=False,
                violation_code=InterlockViolationCode.VENT_PRESSURE_TOO_HIGH,
                reason=(
                    f"segment pressure {req.upstream_mpa:.3f} MPa exceeds safe blowdown limit "
                    f"{matrix.vent_max_upstream_mpa:.3f} MPa"
                ),
                matrix_version=matrix.version_id,
                evaluated_diff_mpa=diff_mpa,
                checked_rules=tuple(checked),
            )
        return InterlockRuleResult(
            allowed=True,
            violation_code=None,
            reason=f"vent {req.valve_id} cleared with isolated main valves",
            matrix_version=matrix.version_id,
            evaluated_diff_mpa=diff_mpa,
            checked_rules=tuple(checked),
        )
