from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..ndjson_char_lexer.contracts import ParsedJsonFrame
from .contracts import (
    FsmConfig,
    FsmRejectionCode,
    FsmTransitionResult,
    SwitchingStepIntent,
    TicketStage,
)

ALLOWED_STAGE_TRANSITIONS: dict[TicketStage, frozenset[TicketStage]] = {
    TicketStage.INIT: frozenset({TicketStage.PREPARE}),
    TicketStage.PREPARE: frozenset({TicketStage.PREPARE, TicketStage.DEPRESSURIZE}),
    TicketStage.DEPRESSURIZE: frozenset({TicketStage.DEPRESSURIZE, TicketStage.SWITCH}),
    TicketStage.SWITCH: frozenset({TicketStage.SWITCH, TicketStage.VERIFY}),
    TicketStage.VERIFY: frozenset({TicketStage.VERIFY, TicketStage.CLOSED}),
    TicketStage.CLOSED: frozenset(),
}

STAGE_ALLOWED_TOOLS: dict[TicketStage, frozenset[str]] = {
    TicketStage.PREPARE: frozenset({"inspect_pressure", "read_valve_pos", "station_memo"}),
    TicketStage.DEPRESSURIZE: frozenset(
        {"inspect_pressure", "read_valve_pos", "station_memo", "open_bypass", "equalize_pressure", "vent_segment"}
    ),
    TicketStage.SWITCH: frozenset(
        {
            "inspect_pressure",
            "read_valve_pos",
            "station_memo",
            "open_main_valve",
            "close_main_valve",
            "close_bypass",
            "open_bypass",
            "lock_valve_group",
        }
    ),
    TicketStage.VERIFY: frozenset(
        {
            "inspect_pressure",
            "read_valve_pos",
            "check_seal_sensor",
            "station_memo",
            "lock_valve_group",
            "sign_off_ticket",
        }
    ),
}

ALL_KNOWN_TOOLS = frozenset().union(*STAGE_ALLOWED_TOOLS.values())


@dataclass
class _SessionFsmState:
    session_id: str
    station_id: str
    matrix_version: str
    current_stage: TicketStage = TicketStage.INIT
    stale_version: bool = False
    stage_counts: dict[TicketStage, int] = field(default_factory=dict)
    last_tool_sig: tuple[str, str | None] | None = None
    repeat_count: int = 0
    committed_step_ids: list[str] = field(default_factory=list)


class ValveSequenceFsm:
    """Four-stage switching ticket protocol FSM with two-phase preview and commit."""

    def __init__(self, config: FsmConfig | None = None) -> None:
        self._config = config or FsmConfig()
        self._config.validate()
        self._states: dict[str, _SessionFsmState] = {}

    def register_session(self, session_id: str, station_id: str, matrix_version: str) -> None:
        self._states[session_id] = _SessionFsmState(
            session_id=session_id,
            station_id=station_id,
            matrix_version=matrix_version,
        )

    def get_stage(self, session_id: str) -> TicketStage:
        state = self._states.get(session_id)
        if state is None:
            raise KeyError(f"FSM session not registered: {session_id}")
        return state.current_stage

    def get_session_matrix_version(self, session_id: str) -> str:
        state = self._states.get(session_id)
        if state is None:
            raise KeyError(f"FSM session not registered: {session_id}")
        return state.matrix_version

    def mark_session_stale(self, session_id: str) -> None:
        state = self._states.get(session_id)
        if state is not None:
            state.stale_version = True

    def is_session_stale(self, session_id: str) -> bool:
        state = self._states.get(session_id)
        return bool(state and state.stale_version)

    def _optional_float(self, payload: dict[str, Any], key: str) -> float | None:
        val = payload.get(key)
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, (int, float)):
            return float(val)
        return None

    def _optional_str(self, payload: dict[str, Any], key: str) -> str | None:
        val = payload.get(key)
        if val is None:
            return None
        return str(val) if isinstance(val, str) else None

    def preview_frame(
        self,
        session_id: str,
        frame: ParsedJsonFrame,
        active_matrix_version: str | None = None,
    ) -> FsmTransitionResult:
        state = self._states.get(session_id)
        if state is None:
            raise KeyError(f"FSM session not registered: {session_id}")

        prev = state.current_stage
        if state.stale_version or (active_matrix_version and active_matrix_version != state.matrix_version):
            return FsmTransitionResult(
                accepted=False,
                previous_stage=prev,
                next_stage=prev,
                intent=None,
                rejection_code=FsmRejectionCode.MATRIX_VERSION_STALE,
                reason=(
                    f"session {session_id} matrix version {state.matrix_version} is stale "
                    f"(active={active_matrix_version})"
                ),
            )

        if prev == TicketStage.CLOSED:
            return FsmTransitionResult(
                accepted=False,
                previous_stage=prev,
                next_stage=prev,
                intent=None,
                rejection_code=FsmRejectionCode.TICKET_ALREADY_CLOSED,
                reason=f"ticket session {session_id} is already signed off and closed",
            )

        payload = frame.payload
        step_id = self._optional_str(payload, "step_id")
        stage_raw = self._optional_str(payload, "stage")
        tool = self._optional_str(payload, "tool")
        station_id = self._optional_str(payload, "station_id") or state.station_id
        if not step_id or not stage_raw or not tool:
            return FsmTransitionResult(
                accepted=False,
                previous_stage=prev,
                next_stage=prev,
                intent=None,
                rejection_code=FsmRejectionCode.MISSING_REQUIRED_FIELDS,
                reason="frame requires string fields step_id, stage, and tool",
            )

        try:
            target_stage = TicketStage(stage_raw.strip().upper())
        except ValueError:
            return FsmTransitionResult(
                accepted=False,
                previous_stage=prev,
                next_stage=prev,
                intent=None,
                rejection_code=FsmRejectionCode.UNKNOWN_STAGE,
                reason=f"unknown ticket stage {stage_raw!r}",
            )

        if target_stage in (TicketStage.INIT, TicketStage.CLOSED):
            return FsmTransitionResult(
                accepted=False,
                previous_stage=prev,
                next_stage=prev,
                intent=None,
                rejection_code=FsmRejectionCode.UNKNOWN_STAGE,
                reason=f"stage {target_stage.value} cannot be invoked directly by tool call",
            )

        if tool not in ALL_KNOWN_TOOLS:
            return FsmTransitionResult(
                accepted=False,
                previous_stage=prev,
                next_stage=prev,
                intent=None,
                rejection_code=FsmRejectionCode.UNKNOWN_TOOL,
                reason=f"unrecognized switching ticket tool {tool!r}",
            )

        if target_stage not in ALLOWED_STAGE_TRANSITIONS[prev]:
            return FsmTransitionResult(
                accepted=False,
                previous_stage=prev,
                next_stage=prev,
                intent=None,
                rejection_code=FsmRejectionCode.ILLEGAL_STAGE_TRANSITION,
                reason=f"illegal stage transition {prev.value} -> {target_stage.value}",
            )

        if tool not in STAGE_ALLOWED_TOOLS[target_stage]:
            return FsmTransitionResult(
                accepted=False,
                previous_stage=prev,
                next_stage=prev,
                intent=None,
                rejection_code=FsmRejectionCode.STAGE_TOOL_MISMATCH,
                reason=f"tool {tool!r} is not permitted in stage {target_stage.value}",
            )

        stage_count = state.stage_counts.get(target_stage, 0)
        if stage_count >= self._config.max_steps_per_stage:
            return FsmTransitionResult(
                accepted=False,
                previous_stage=prev,
                next_stage=prev,
                intent=None,
                rejection_code=FsmRejectionCode.STAGE_STEP_LIMIT_EXCEEDED,
                reason=f"stage {target_stage.value} exceeded {self._config.max_steps_per_stage} steps",
            )

        valve_id = self._optional_str(payload, "valve_id")
        sig = (tool, valve_id)
        projected_repeat = state.repeat_count + 1 if state.last_tool_sig == sig else 1
        if projected_repeat > self._config.max_repeat_same_tool:
            return FsmTransitionResult(
                accepted=False,
                previous_stage=prev,
                next_stage=prev,
                intent=None,
                rejection_code=FsmRejectionCode.REPEATED_TOOL_LOOP,
                reason=f"tool loop detected: {tool} on {valve_id} repeated {projected_repeat} times",
            )

        idem_key = self._optional_str(payload, "idem_key") or f"{session_id}:{step_id}"
        intent = SwitchingStepIntent(
            session_id=session_id,
            step_id=step_id,
            stage=target_stage,
            tool=tool,
            station_id=station_id,
            station_name=self._optional_str(payload, "station_name") or station_id,
            valve_id=valve_id,
            target_pos=self._optional_str(payload, "target_pos"),
            upstream_mpa=self._optional_float(payload, "upstream_mpa"),
            downstream_mpa=self._optional_float(payload, "downstream_mpa"),
            leak_ppm=self._optional_float(payload, "leak_ppm"),
            operator=self._optional_str(payload, "operator"),
            remark=self._optional_str(payload, "remark"),
            idempotency_key=idem_key,
            line_no=frame.line_no,
            byte_start=frame.byte_start,
            byte_end=frame.byte_end,
            char_start=frame.char_start,
            char_end=frame.char_end,
            field_spans=dict(frame.field_spans),
            raw_payload=dict(payload),
        )
        next_stage = TicketStage.CLOSED if tool == "sign_off_ticket" else target_stage
        return FsmTransitionResult(
            accepted=True,
            previous_stage=prev,
            next_stage=next_stage,
            intent=intent,
            rejection_code=None,
            reason=f"transition {prev.value} -> {next_stage.value} validated",
        )

    def commit_transition(self, result: FsmTransitionResult) -> TicketStage:
        if not result.accepted or result.intent is None:
            raise ValueError("cannot commit a rejected FSM transition")
        intent = result.intent
        state = self._states[intent.session_id]
        state.current_stage = result.next_stage
        state.stage_counts[intent.stage] = state.stage_counts.get(intent.stage, 0) + 1
        sig = (intent.tool, intent.valve_id)
        if state.last_tool_sig == sig:
            state.repeat_count += 1
        else:
            state.last_tool_sig = sig
            state.repeat_count = 1
        state.committed_step_ids.append(intent.step_id)
        return state.current_stage

    def check_eof_state(self, session_id: str) -> FsmTransitionResult:
        state = self._states[session_id]
        if state.current_stage in (TicketStage.DEPRESSURIZE, TicketStage.SWITCH):
            return FsmTransitionResult(
                accepted=False,
                previous_stage=state.current_stage,
                next_stage=state.current_stage,
                intent=None,
                rejection_code=FsmRejectionCode.UNCLOSED_STAGE_AT_EOF,
                reason=f"stream ended in active switching stage {state.current_stage.value} before VERIFY",
            )
        return FsmTransitionResult(
            accepted=True,
            previous_stage=state.current_stage,
            next_stage=state.current_stage,
            intent=None,
            rejection_code=None,
            reason=f"EOF stage {state.current_stage.value} consistent",
        )
