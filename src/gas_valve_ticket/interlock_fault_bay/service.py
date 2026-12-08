from __future__ import annotations

from ..interlock_rule_guard.contracts import InterlockViolationCode
from ..station_ticket_ledger.service import StationTicketLedger
from ..valve_sequence_fsm.contracts import FsmRejectionCode, SwitchingStepIntent
from .contracts import (
    FaultCategory,
    QuarantinedFault,
    RecoveryDirective,
    SessionFaultSummary,
)

VERSION_DRIFT_CODES = frozenset(
    {
        InterlockViolationCode.MATRIX_VERSION_MISMATCH.value,
        FsmRejectionCode.MATRIX_VERSION_STALE.value,
        "STALE_MATRIX_VERSION",
    }
)

RESYNC_LINE_CODES = frozenset(
    {
        "INVALID_UTF8_SEQUENCE",
        "LINE_TOO_LONG",
        "INVALID_JSON_SYNTAX",
        "UNCLOSED_STRING",
        "UNCLOSED_JSON_FRAME",
        "EXCESSIVE_NESTING",
        "STRING_TOO_LONG",
        "TOO_MANY_KEYS",
        "INVALID_ESCAPE",
        "INVALID_NUMBER",
        "NON_OBJECT_FRAME",
    }
)

WARNING_ONLY_CODES = frozenset({"GB18030_FALLBACK_USED"})


class InterlockFaultBay:
    """Isolates malformed frames, interlock breaches, and stale versions without breaking stream flow."""

    def __init__(self, ledger: StationTicketLedger) -> None:
        self._ledger = ledger
        self._session_faults: dict[str, list[QuarantinedFault]] = {}

    def classify_directive(self, fault_code: str) -> RecoveryDirective:
        if fault_code in WARNING_ONLY_CODES:
            return RecoveryDirective.RECORD_WARNING_CONTINUE
        if fault_code in VERSION_DRIFT_CODES:
            return RecoveryDirective.QUARANTINE_PENDING_AND_HALT_COMMITS
        if fault_code in RESYNC_LINE_CODES:
            return RecoveryDirective.RESYNC_NEXT_LINE
        return RecoveryDirective.DROP_FRAME_CONTINUE

    def isolate_fault(
        self,
        session_id: str,
        station_id: str,
        category: FaultCategory,
        fault_code: str,
        detail: str,
        line_no: int,
        byte_offset: int,
        raw_excerpt: str,
        matrix_version: str,
    ) -> QuarantinedFault:
        directive = self.classify_directive(fault_code)
        audit = self._ledger.record_fault(
            session_id=session_id,
            station_id=station_id,
            fault_code=fault_code,
            detail=detail,
            line_no=line_no,
            byte_offset=byte_offset,
            raw_excerpt=raw_excerpt,
            matrix_version=matrix_version,
        )
        record = QuarantinedFault(
            fault_id=audit.fault_id,
            session_id=session_id,
            station_id=station_id,
            category=category,
            fault_code=fault_code,
            detail=detail,
            line_no=line_no,
            byte_offset=byte_offset,
            raw_excerpt=audit.raw_excerpt,
            matrix_version=matrix_version,
            directive=directive,
        )
        self._session_faults.setdefault(session_id, []).append(record)
        return record

    def isolate_interlock_violation(
        self,
        intent: SwitchingStepIntent,
        code: InterlockViolationCode,
        detail: str,
        matrix_version: str,
    ) -> QuarantinedFault:
        category = (
            FaultCategory.VERSION_DRIFT
            if code == InterlockViolationCode.MATRIX_VERSION_MISMATCH
            else FaultCategory.INTERLOCK
        )
        excerpt = f"step={intent.step_id} tool={intent.tool} valve={intent.valve_id}"
        return self.isolate_fault(
            session_id=intent.session_id,
            station_id=intent.station_id,
            category=category,
            fault_code=code.value,
            detail=detail,
            line_no=intent.line_no,
            byte_offset=intent.byte_start,
            raw_excerpt=excerpt,
            matrix_version=matrix_version,
        )

    def isolate_fsm_rejection(
        self,
        session_id: str,
        station_id: str,
        code: FsmRejectionCode,
        detail: str,
        line_no: int,
        byte_offset: int,
        raw_excerpt: str,
        matrix_version: str,
    ) -> QuarantinedFault:
        category = (
            FaultCategory.VERSION_DRIFT
            if code == FsmRejectionCode.MATRIX_VERSION_STALE
            else FaultCategory.SEQUENCE_FSM
        )
        return self.isolate_fault(
            session_id=session_id,
            station_id=station_id,
            category=category,
            fault_code=code.value,
            detail=detail,
            line_no=line_no,
            byte_offset=byte_offset,
            raw_excerpt=raw_excerpt,
            matrix_version=matrix_version,
        )

    def quarantine_stale_intents(
        self,
        session_id: str,
        station_id: str,
        stale_intents: list[SwitchingStepIntent],
        stale_version: str,
        active_version: str,
    ) -> list[QuarantinedFault]:
        quarantined: list[QuarantinedFault] = []
        for intent in stale_intents:
            rec = self.isolate_fault(
                session_id=session_id,
                station_id=station_id,
                category=FaultCategory.VERSION_DRIFT,
                fault_code="STALE_MATRIX_VERSION",
                detail=(
                    f"uncommitted buffered step {intent.step_id} ({intent.tool}) quarantined: "
                    f"bound version {stale_version} invalidated by active {active_version}"
                ),
                line_no=intent.line_no,
                byte_offset=intent.byte_start,
                raw_excerpt=f"step={intent.step_id} tool={intent.tool} valve={intent.valve_id}",
                matrix_version=stale_version,
            )
            quarantined.append(rec)
        return quarantined

    def list_session_faults(self, session_id: str) -> list[QuarantinedFault]:
        return list(self._session_faults.get(session_id, ()))

    def summarize_session(self, session_id: str) -> SessionFaultSummary:
        faults = self._session_faults.get(session_id, [])
        by_category: dict[str, int] = {}
        by_code: dict[str, int] = {}
        halted = False
        for item in faults:
            cat_key = item.category.value
            by_category[cat_key] = by_category.get(cat_key, 0) + 1
            by_code[item.fault_code] = by_code.get(item.fault_code, 0) + 1
            if item.directive == RecoveryDirective.QUARANTINE_PENDING_AND_HALT_COMMITS:
                halted = True
        return SessionFaultSummary(
            session_id=session_id,
            total_faults=len(faults),
            by_category=by_category,
            by_code=by_code,
            stream_usable=not halted,
        )
