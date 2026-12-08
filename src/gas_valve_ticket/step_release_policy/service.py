from __future__ import annotations

from dataclasses import dataclass, field

from ..interlock_fault_bay.contracts import FaultCategory, QuarantinedFault
from ..interlock_fault_bay.service import InterlockFaultBay
from ..interlock_rule_guard.contracts import InterlockCheckRequest
from ..interlock_rule_guard.service import InterlockRuleGuard
from ..ndjson_char_lexer.contracts import ParsedJsonFrame
from ..station_ticket_ledger.contracts import OptimisticLockError
from ..station_ticket_ledger.service import StationTicketLedger
from ..valve_sequence_fsm.contracts import FsmTransitionResult, SwitchingStepIntent, TicketStage
from ..valve_sequence_fsm.service import ValveSequenceFsm
from .contracts import (
    ReleaseDecision,
    ReleaseLane,
    ReleasedStepEvent,
    StepReleaseOutcome,
)

EARLY_EMIT_TOOLS = frozenset({"inspect_pressure", "read_valve_pos", "check_seal_sensor", "station_memo"})

DEFAULT_TOOL_TARGET_POS: dict[str, str | None] = {
    "open_bypass": "OPEN",
    "close_bypass": "CLOSED",
    "open_main_valve": "OPEN",
    "close_main_valve": "CLOSED",
    "vent_segment": "OPEN",
    "equalize_pressure": None,
    "lock_valve_group": None,
    "sign_off_ticket": None,
}


@dataclass
class _PendingActuation:
    intent: SwitchingStepIntent
    next_stage: TicketStage
    expected_revision_override: int | None = None


@dataclass
class _SessionReleaseState:
    session_id: str
    station_id: str
    matrix_version: str
    staged_mode: bool = False
    pending_actuations: list[_PendingActuation] = field(default_factory=list)
    emitted_events: list[ReleasedStepEvent] = field(default_factory=list)


class StepReleasePolicy:
    """Arbitrates immediate read-only telemetry early-emit vs buffered interlock-gated commits."""

    def __init__(
        self,
        ledger: StationTicketLedger,
        fsm: ValveSequenceFsm,
        guard: InterlockRuleGuard,
        fault_bay: InterlockFaultBay,
    ) -> None:
        self._ledger = ledger
        self._fsm = fsm
        self._guard = guard
        self._fault_bay = fault_bay
        self._sessions: dict[str, _SessionReleaseState] = {}

    def register_session(
        self,
        session_id: str,
        station_id: str,
        matrix_version: str,
        staged_mode: bool = False,
    ) -> None:
        self._sessions[session_id] = _SessionReleaseState(
            session_id=session_id,
            station_id=station_id,
            matrix_version=matrix_version,
            staged_mode=staged_mode,
        )

    def pending_actuation_count(self, session_id: str) -> int:
        st = self._sessions.get(session_id)
        return len(st.pending_actuations) if st is not None else 0

    def list_emitted_events(self, session_id: str) -> list[ReleasedStepEvent]:
        st = self._sessions.get(session_id)
        return list(st.emitted_events) if st is not None else []

    def _find_committed_idempotency(
        self,
        session_id: str,
        idempotency_key: str,
    ) -> ReleasedStepEvent | None:
        for receipt in self._ledger.list_committed_steps(session_id):
            if receipt.idempotency_key == idempotency_key:
                meta = receipt.payload
                return ReleasedStepEvent(
                    session_id=session_id,
                    step_id=receipt.step_id,
                    stage=str(meta.get("stage", "UNKNOWN")),
                    tool=receipt.tool,
                    station_id=str(meta.get("station_id", "")),
                    station_name=str(meta.get("station_name", "")),
                    valve_id=receipt.valve_id,
                    target_pos=receipt.target_pos,
                    lane=ReleaseLane.INTERLOCK_COMMITTED,
                    decision=ReleaseDecision.DEDUPLICATED,
                    matrix_version=receipt.matrix_version,
                    state_revision=receipt.state_revision,
                    deduplicated=True,
                    line_no=int(meta.get("line_no", 0)),
                    byte_start=int(meta.get("byte_start", 0)),
                    byte_end=int(meta.get("byte_end", 0)),
                    char_start=int(meta.get("char_start", 0)),
                    char_end=int(meta.get("char_end", 0)),
                    remark=meta.get("remark"),
                )
        return None

    def process_frame(
        self,
        session_id: str,
        frame: ParsedJsonFrame,
        expected_revision_override: int | None = None,
    ) -> StepReleaseOutcome:
        st = self._sessions[session_id]
        active_matrix = self._ledger.get_active_matrix(st.station_id)
        raw_idem = frame.payload.get("idem_key")
        if isinstance(raw_idem, str) and raw_idem:
            dup = self._find_committed_idempotency(session_id, raw_idem)
            if dup is not None:
                st.emitted_events.append(dup)
                return StepReleaseOutcome(
                    events=(dup,),
                    faults=(),
                    buffered_count=len(st.pending_actuations),
                )

        fsm_res = self._fsm.preview_frame(
            session_id=session_id,
            frame=frame,
            active_matrix_version=active_matrix.version_id,
        )
        if not fsm_res.accepted or fsm_res.intent is None:
            assert fsm_res.rejection_code is not None
            fault = self._fault_bay.isolate_fsm_rejection(
                session_id=session_id,
                station_id=st.station_id,
                code=fsm_res.rejection_code,
                detail=fsm_res.reason,
                line_no=frame.line_no,
                byte_offset=frame.byte_start,
                raw_excerpt=f"step={frame.payload.get('step_id')} stage={frame.payload.get('stage')} tool={frame.payload.get('tool')}",
                matrix_version=st.matrix_version,
            )
            return StepReleaseOutcome(
                events=(),
                faults=(fault,),
                buffered_count=len(st.pending_actuations),
            )

        intent = fsm_res.intent
        if intent.tool in EARLY_EMIT_TOOLS:
            return self._handle_early_inspection(st, intent, fsm_res)

        hold_flag = bool(frame.payload.get("hold_for_confirm", False))
        override_rev = expected_revision_override
        raw_expected = frame.payload.get("expected_revision")
        if override_rev is None and isinstance(raw_expected, int) and not isinstance(raw_expected, bool):
            override_rev = raw_expected

        st.pending_actuations.append(
            _PendingActuation(
                intent=intent,
                next_stage=fsm_res.next_stage,
                expected_revision_override=override_rev,
            )
        )
        if st.staged_mode or hold_flag:
            return StepReleaseOutcome(
                events=(),
                faults=(),
                buffered_count=len(st.pending_actuations),
            )
        return self.flush_pending_actuations(session_id)

    def _handle_early_inspection(
        self,
        st: _SessionReleaseState,
        intent: SwitchingStepIntent,
        fsm_res,
    ) -> StepReleaseOutcome:
        req = InterlockCheckRequest(
            station_id=st.station_id,
            matrix_version=st.matrix_version,
            tool=intent.tool,
            valve_id=intent.valve_id,
            target_pos=None,
            upstream_mpa=intent.upstream_mpa,
            downstream_mpa=intent.downstream_mpa,
            leak_ppm=intent.leak_ppm,
            operator=intent.operator,
        )
        guard_res = self._guard.evaluate(req)
        if not guard_res.allowed:
            assert guard_res.violation_code is not None
            fault = self._fault_bay.isolate_interlock_violation(
                intent=intent,
                code=guard_res.violation_code,
                detail=guard_res.reason,
                matrix_version=st.matrix_version,
            )
            return StepReleaseOutcome(
                events=(),
                faults=(fault,),
                buffered_count=len(st.pending_actuations),
            )

        self._fsm.commit_transition(fsm_res)
        event = ReleasedStepEvent(
            session_id=st.session_id,
            step_id=intent.step_id,
            stage=intent.stage.value,
            tool=intent.tool,
            station_id=st.station_id,
            station_name=intent.station_name,
            valve_id=intent.valve_id,
            target_pos=None,
            lane=ReleaseLane.EARLY_INSPECTION,
            decision=ReleaseDecision.EMITTED,
            matrix_version=st.matrix_version,
            state_revision=None,
            deduplicated=False,
            line_no=intent.line_no,
            byte_start=intent.byte_start,
            byte_end=intent.byte_end,
            char_start=intent.char_start,
            char_end=intent.char_end,
            field_spans=dict(intent.field_spans),
            checked_rules=guard_res.checked_rules,
            evaluated_diff_mpa=guard_res.evaluated_diff_mpa,
            remark=intent.remark,
        )
        st.emitted_events.append(event)
        return StepReleaseOutcome(
            events=(event,),
            faults=(),
            buffered_count=len(st.pending_actuations),
        )

    def flush_pending_actuations(self, session_id: str) -> StepReleaseOutcome:
        st = self._sessions[session_id]
        if not st.pending_actuations:
            return StepReleaseOutcome(events=(), faults=(), buffered_count=0)

        events: list[ReleasedStepEvent] = []
        faults: list[QuarantinedFault] = []
        queue = list(st.pending_actuations)
        st.pending_actuations.clear()

        for item in queue:
            intent = item.intent
            active_matrix = self._ledger.get_active_matrix(st.station_id)
            if self._fsm.is_session_stale(st.session_id) or active_matrix.version_id != st.matrix_version:
                faults.extend(
                    self._fault_bay.quarantine_stale_intents(
                        session_id=st.session_id,
                        station_id=st.station_id,
                        stale_intents=[intent],
                        stale_version=st.matrix_version,
                        active_version=active_matrix.version_id,
                    )
                )
                continue
            resolved_target = intent.target_pos or DEFAULT_TOOL_TARGET_POS.get(intent.tool)
            snap = self._ledger.get_valve_snapshot(st.station_id)
            req = InterlockCheckRequest(
                station_id=st.station_id,
                matrix_version=st.matrix_version,
                tool=intent.tool,
                valve_id=intent.valve_id,
                target_pos=resolved_target,
                upstream_mpa=intent.upstream_mpa,
                downstream_mpa=intent.downstream_mpa,
                leak_ppm=intent.leak_ppm,
                operator=intent.operator,
            )
            guard_res = self._guard.evaluate(req, snapshot=snap)
            if not guard_res.allowed:
                assert guard_res.violation_code is not None
                faults.append(
                    self._fault_bay.isolate_interlock_violation(
                        intent=intent,
                        code=guard_res.violation_code,
                        detail=guard_res.reason,
                        matrix_version=st.matrix_version,
                    )
                )
                continue

            expected_rev = (
                item.expected_revision_override
                if item.expected_revision_override is not None
                else snap.state_revision
            )
            try:
                receipt = self._ledger.commit_valve_step(
                    session_id=st.session_id,
                    step_id=intent.step_id,
                    idempotency_key=intent.idempotency_key,
                    tool=intent.tool,
                    valve_id=intent.valve_id,
                    target_pos=resolved_target,
                    expected_revision=expected_rev,
                    matrix_version=st.matrix_version,
                    next_stage=item.next_stage.value,
                    payload={
                        "stage": intent.stage.value,
                        "station_id": st.station_id,
                        "station_name": intent.station_name,
                        "line_no": intent.line_no,
                        "byte_start": intent.byte_start,
                        "byte_end": intent.byte_end,
                        "char_start": intent.char_start,
                        "char_end": intent.char_end,
                        "remark": intent.remark,
                    },
                    mark_signed_off=(intent.tool == "sign_off_ticket"),
                )
            except OptimisticLockError as exc:
                faults.append(
                    self._fault_bay.isolate_fault(
                        session_id=st.session_id,
                        station_id=st.station_id,
                        category=FaultCategory.COMMIT_CONFLICT,
                        fault_code="OPTIMISTIC_LOCK_CONFLICT",
                        detail=str(exc),
                        line_no=intent.line_no,
                        byte_offset=intent.byte_start,
                        raw_excerpt=f"step={intent.step_id} tool={intent.tool} rev={expected_rev}",
                        matrix_version=st.matrix_version,
                    )
                )
                continue

            if not receipt.deduplicated:
                self._fsm.commit_transition(
                    self._fsm_result_for_commit(intent, item.next_stage)
                )

            event = ReleasedStepEvent(
                session_id=st.session_id,
                step_id=intent.step_id,
                stage=intent.stage.value,
                tool=intent.tool,
                station_id=st.station_id,
                station_name=intent.station_name,
                valve_id=receipt.valve_id,
                target_pos=receipt.target_pos,
                lane=ReleaseLane.INTERLOCK_COMMITTED,
                decision=ReleaseDecision.DEDUPLICATED if receipt.deduplicated else ReleaseDecision.COMMITTED,
                matrix_version=receipt.matrix_version,
                state_revision=receipt.state_revision,
                deduplicated=receipt.deduplicated,
                line_no=intent.line_no,
                byte_start=intent.byte_start,
                byte_end=intent.byte_end,
                char_start=intent.char_start,
                char_end=intent.char_end,
                field_spans=dict(intent.field_spans),
                checked_rules=guard_res.checked_rules,
                evaluated_diff_mpa=guard_res.evaluated_diff_mpa,
                remark=intent.remark,
            )
            st.emitted_events.append(event)
            events.append(event)

        return StepReleaseOutcome(
            events=tuple(events),
            faults=tuple(faults),
            buffered_count=len(st.pending_actuations),
        )

    def _fsm_result_for_commit(
        self,
        intent: SwitchingStepIntent,
        next_stage: TicketStage,
    ) -> FsmTransitionResult:
        prev = self._fsm.get_stage(intent.session_id)
        return FsmTransitionResult(
            accepted=True,
            previous_stage=prev,
            next_stage=next_stage,
            intent=intent,
            rejection_code=None,
            reason="committed via step_release_policy",
        )

    def invalidate_sessions_for_matrix_change(
        self,
        station_id: str,
        active_version: str,
        invalidated_session_ids: list[str],
    ) -> list[QuarantinedFault]:
        quarantined: list[QuarantinedFault] = []
        for sid in invalidated_session_ids:
            self._fsm.mark_session_stale(sid)
            st = self._sessions.get(sid)
            if st is None or st.station_id != station_id:
                continue
            pending_intents = [item.intent for item in st.pending_actuations]
            st.pending_actuations.clear()
            if pending_intents:
                quarantined.extend(
                    self._fault_bay.quarantine_stale_intents(
                        session_id=sid,
                        station_id=station_id,
                        stale_intents=pending_intents,
                        stale_version=st.matrix_version,
                        active_version=active_version,
                    )
                )
        return quarantined
