from __future__ import annotations

import json
import random
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .compressor_pipe_intake.contracts import IntakeChunkBatch, IntakeConfig, PipeStreamBinding
from .compressor_pipe_intake.service import CompressorPipeIntake
from .interlock_fault_bay.contracts import FaultCategory, QuarantinedFault, SessionFaultSummary
from .interlock_fault_bay.service import InterlockFaultBay
from .interlock_rule_guard.service import InterlockRuleGuard
from .ndjson_char_lexer.contracts import LexerConfig
from .ndjson_char_lexer.service import NdjsonCharLexer
from .station_ticket_ledger.contracts import (
    InterlockMatrixVersion,
    SessionStatus,
    StepCommitReceipt,
    TicketSessionRecord,
    ValveSnapshot,
)
from .station_ticket_ledger.service import StationTicketLedger
from .step_release_policy.contracts import ReleasedStepEvent
from .step_release_policy.service import StepReleasePolicy
from .utf8_line_stitcher.contracts import StitchIssueCode
from .valve_sequence_fsm.contracts import FsmConfig
from .valve_sequence_fsm.service import ValveSequenceFsm

FALLBACK_STATION_CONFIG: dict[str, Any] = {
    "station_id": "ST-ZHONGWEI-01",
    "station_name": "中卫压气站一号压缩机区",
    "matrix_version": "IMX-2026.01",
    "max_diff_pressure_mpa": 0.35,
    "min_pipe_pressure_mpa": 1.2,
    "max_pipe_pressure_mpa": 10.5,
    "vent_max_upstream_mpa": 0.85,
    "bypass_pairs": {
        "MV-IN-101": "BV-101",
        "MV-OUT-102": "BV-102",
    },
    "vent_isolation_map": {
        "VV-103": ["MV-IN-101", "MV-OUT-102"],
    },
    "initial_valves": {
        "MV-IN-101": "CLOSED",
        "MV-OUT-102": "CLOSED",
        "BV-101": "CLOSED",
        "BV-102": "CLOSED",
        "VV-103": "CLOSED",
        "ASV-104": "OPEN",
        "SDV-105": "OPEN",
    },
}


def load_defaults_config() -> dict[str, Any]:
    cfg_path = Path(__file__).resolve().parents[2] / "config" / "defaults.json"
    if cfg_path.is_file():
        try:
            return json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return {"default_station": dict(FALLBACK_STATION_CONFIG)}


def build_default_matrix(station_cfg: dict[str, Any] | None = None) -> tuple[InterlockMatrixVersion, dict[str, str]]:
    cfg = station_cfg or load_defaults_config().get("default_station", FALLBACK_STATION_CONFIG)
    initial_valves = {str(k): str(v) for k, v in cfg["initial_valves"].items()}
    matrix = InterlockMatrixVersion(
        station_id=str(cfg["station_id"]),
        version_id=str(cfg["matrix_version"]),
        revision_seq=1,
        max_diff_pressure_mpa=float(cfg["max_diff_pressure_mpa"]),
        min_pipe_pressure_mpa=float(cfg["min_pipe_pressure_mpa"]),
        max_pipe_pressure_mpa=float(cfg["max_pipe_pressure_mpa"]),
        vent_max_upstream_mpa=float(cfg["vent_max_upstream_mpa"]),
        bypass_pairs={str(k): str(v) for k, v in cfg["bypass_pairs"].items()},
        vent_isolation_map={str(k): [str(x) for x in v] for k, v in cfg["vent_isolation_map"].items()},
        allowed_valves=tuple(sorted(initial_valves.keys())),
        is_active=True,
        parent_version_id=None,
    )
    return matrix, initial_valves


@dataclass(frozen=True)
class StreamFeedReport:
    session_id: str
    station_id: str
    matrix_version: str
    events: tuple[ReleasedStepEvent, ...] = field(default_factory=tuple)
    faults: tuple[QuarantinedFault, ...] = field(default_factory=tuple)
    accepted_bytes: int = 0
    pending_bytes: int = 0
    buffered_actuations: int = 0
    bom_detected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "station_id": self.station_id,
            "matrix_version": self.matrix_version,
            "events": [e.to_dict() for e in self.events],
            "faults": [f.to_dict() for f in self.faults],
            "accepted_bytes": self.accepted_bytes,
            "pending_bytes": self.pending_bytes,
            "buffered_actuations": self.buffered_actuations,
            "bom_detected": self.bom_detected,
        }


class SwitchingTicketCoordinator:
    """End-to-end streaming switching ticket pipeline coordinating all 8 domain modules."""

    def __init__(
        self,
        db_path: str | Path,
        intake_config: IntakeConfig | None = None,
        lexer_config: LexerConfig | None = None,
        fsm_config: FsmConfig | None = None,
        bootstrap_default: bool = True,
    ) -> None:
        defaults = load_defaults_config()
        intake_raw = defaults.get("intake", {})
        lexer_raw = defaults.get("lexer", {})
        fsm_raw = defaults.get("fsm", {})

        self.ledger = StationTicketLedger(db_path)
        self.intake = CompressorPipeIntake(
            self.ledger,
            config=intake_config
            or IntakeConfig(
                max_session_buffer_bytes=int(intake_raw.get("max_session_buffer_bytes", 65536)),
                max_line_bytes=int(intake_raw.get("max_line_bytes", 16384)),
                max_global_pending_bytes=int(intake_raw.get("max_global_pending_bytes", 524288)),
                max_active_sessions=int(intake_raw.get("max_active_sessions", 64)),
            ),
        )
        self._lexer_config = lexer_config or LexerConfig(
            max_nesting_depth=int(lexer_raw.get("max_nesting_depth", 16)),
            max_string_chars=int(lexer_raw.get("max_string_chars", 8192)),
            max_keys_per_object=int(lexer_raw.get("max_keys_per_object", 64)),
        )
        self._lexers: dict[str, NdjsonCharLexer] = {}
        self.fsm = ValveSequenceFsm(
            config=fsm_config
            or FsmConfig(
                max_steps_per_stage=int(fsm_raw.get("max_steps_per_stage", 24)),
                max_repeat_same_tool=int(fsm_raw.get("max_repeat_same_tool", 4)),
            )
        )
        self.guard = InterlockRuleGuard(self.ledger)
        self.fault_bay = InterlockFaultBay(self.ledger)
        self.release_policy = StepReleasePolicy(
            ledger=self.ledger,
            fsm=self.fsm,
            guard=self.guard,
            fault_bay=self.fault_bay,
        )
        if bootstrap_default:
            matrix, valves = build_default_matrix(defaults.get("default_station"))
            self.ledger.bootstrap_station(matrix, valves)

    def close(self) -> None:
        self.ledger.close()

    def bootstrap_station(
        self,
        matrix: InterlockMatrixVersion,
        initial_valves: dict[str, str],
    ) -> ValveSnapshot:
        return self.ledger.bootstrap_station(matrix, initial_valves)

    def open_session(
        self,
        session_id: str,
        station_id: str,
        pipe_segment: str,
        staged_mode: bool = False,
    ) -> PipeStreamBinding:
        binding = self.intake.open_stream(
            session_id=session_id,
            station_id=station_id,
            pipe_segment=pipe_segment,
        )
        self._lexers[session_id] = NdjsonCharLexer(self._lexer_config)
        self.fsm.register_session(session_id, binding.station_id, binding.matrix_version)
        self.release_policy.register_session(
            session_id=session_id,
            station_id=binding.station_id,
            matrix_version=binding.matrix_version,
            staged_mode=staged_mode,
        )
        return binding

    def _process_intake_batch(self, batch: IntakeChunkBatch) -> StreamFeedReport:
        lexer = self._lexers[batch.session_id]
        events: list[ReleasedStepEvent] = []
        faults: list[QuarantinedFault] = []

        issues_by_line: dict[int, list] = {}
        for issue in batch.issues:
            issues_by_line.setdefault(issue.line_no, []).append(issue)
        lines_by_no = {stitched.line_no: stitched for stitched in batch.lines}

        for line_no in sorted(set(issues_by_line) | set(lines_by_no)):
            for issue in issues_by_line.get(line_no, ()):
                faults.append(
                    self.fault_bay.isolate_fault(
                        session_id=batch.session_id,
                        station_id=batch.station_id,
                        category=FaultCategory.ENCODING,
                        fault_code=issue.code.value,
                        detail=issue.detail,
                        line_no=issue.line_no,
                        byte_offset=issue.byte_offset,
                        raw_excerpt=issue.raw_hex,
                        matrix_version=batch.matrix_version,
                    )
                )
            stitched = lines_by_no.get(line_no)
            if stitched is None:
                continue
            frame, lex_fault = lexer.parse_stitched_line(
                line_text=stitched.text,
                line_no=stitched.line_no,
                char_start=stitched.char_start,
                byte_start=stitched.byte_start,
                byte_end=stitched.byte_end,
                terminated=stitched.terminated_by_newline,
            )
            if lex_fault is not None:
                faults.append(
                    self.fault_bay.isolate_fault(
                        session_id=batch.session_id,
                        station_id=batch.station_id,
                        category=FaultCategory.LEXICAL,
                        fault_code=lex_fault.code.value,
                        detail=lex_fault.detail,
                        line_no=lex_fault.line_no,
                        byte_offset=lex_fault.byte_offset,
                        raw_excerpt=lex_fault.raw_excerpt,
                        matrix_version=batch.matrix_version,
                    )
                )
                continue
            if frame is None:
                continue
            outcome = self.release_policy.process_frame(batch.session_id, frame)
            events.extend(outcome.events)
            faults.extend(outcome.faults)

        if batch.lines or batch.issues:
            stage = self.fsm.get_stage(batch.session_id).value
            self.ledger.update_session_progress(
                session_id=batch.session_id,
                consumed_bytes=batch.accepted_bytes,
                last_stage=stage,
            )
        return StreamFeedReport(
            session_id=batch.session_id,
            station_id=batch.station_id,
            matrix_version=batch.matrix_version,
            events=tuple(events),
            faults=tuple(faults),
            accepted_bytes=batch.accepted_bytes,
            pending_bytes=batch.pending_bytes,
            buffered_actuations=self.release_policy.pending_actuation_count(batch.session_id),
            bom_detected=batch.bom_detected,
        )

    def feed_bytes(self, session_id: str, chunk: bytes | bytearray | memoryview) -> StreamFeedReport:
        batch = self.intake.ingest_chunk(session_id, chunk)
        return self._process_intake_batch(batch)

    def flush_actuations(self, session_id: str) -> StreamFeedReport:
        binding = self.intake.get_binding(session_id)
        outcome = self.release_policy.flush_pending_actuations(session_id)
        self.ledger.update_session_progress(
            session_id=session_id,
            consumed_bytes=binding.accepted_bytes,
            last_stage=self.fsm.get_stage(session_id).value,
        )
        return StreamFeedReport(
            session_id=session_id,
            station_id=binding.station_id,
            matrix_version=binding.matrix_version,
            events=outcome.events,
            faults=outcome.faults,
            accepted_bytes=binding.accepted_bytes,
            pending_bytes=binding.staged_bytes + binding.stitcher_pending_bytes,
            buffered_actuations=outcome.buffered_count,
            bom_detected=False,
        )

    def finish_session(self, session_id: str, flush_pending: bool = True) -> StreamFeedReport:
        batch = self.intake.finish_stream(session_id)
        report = self._process_intake_batch(batch)
        events = list(report.events)
        faults = list(report.faults)
        if flush_pending and self.release_policy.pending_actuation_count(session_id) > 0:
            flushed = self.release_policy.flush_pending_actuations(session_id)
            events.extend(flushed.events)
            faults.extend(flushed.faults)
        eof_check = self.fsm.check_eof_state(session_id)
        if not eof_check.accepted and eof_check.rejection_code is not None:
            faults.append(
                self.fault_bay.isolate_fsm_rejection(
                    session_id=session_id,
                    station_id=report.station_id,
                    code=eof_check.rejection_code,
                    detail=eof_check.reason,
                    line_no=0,
                    byte_offset=report.accepted_bytes,
                    raw_excerpt="EOF",
                    matrix_version=report.matrix_version,
                )
            )
        self.ledger.update_session_progress(
            session_id=session_id,
            consumed_bytes=report.accepted_bytes,
            last_stage=self.fsm.get_stage(session_id).value,
        )
        return StreamFeedReport(
            session_id=session_id,
            station_id=report.station_id,
            matrix_version=report.matrix_version,
            events=tuple(events),
            faults=tuple(faults),
            accepted_bytes=report.accepted_bytes,
            pending_bytes=0,
            buffered_actuations=self.release_policy.pending_actuation_count(session_id),
            bom_detected=report.bom_detected,
        )

    def publish_matrix_version(
        self,
        matrix: InterlockMatrixVersion,
    ) -> tuple[InterlockMatrixVersion, list[str], list[QuarantinedFault]]:
        saved, invalidated = self.ledger.publish_matrix_version(matrix)
        quarantined = self.release_policy.invalidate_sessions_for_matrix_change(
            station_id=saved.station_id,
            active_version=saved.version_id,
            invalidated_session_ids=invalidated,
        )
        return saved, invalidated, quarantined

    def rollback_matrix_version(
        self,
        station_id: str,
        target_version_id: str,
    ) -> tuple[InterlockMatrixVersion, list[str], list[QuarantinedFault]]:
        restored, invalidated = self.ledger.rollback_matrix_version(station_id, target_version_id)
        quarantined = self.release_policy.invalidate_sessions_for_matrix_change(
            station_id=station_id,
            active_version=restored.version_id,
            invalidated_session_ids=invalidated,
        )
        return restored, invalidated, quarantined

    def get_session_overview(self, session_id: str) -> dict[str, Any]:
        record: TicketSessionRecord = self.ledger.get_session(session_id)
        committed: list[StepCommitReceipt] = self.ledger.list_committed_steps(session_id)
        summary: SessionFaultSummary = self.fault_bay.summarize_session(session_id)
        events = self.release_policy.list_emitted_events(session_id)
        faults = self.fault_bay.list_session_faults(session_id)
        return {
            "session": record.to_dict(),
            "stage": self.fsm.get_stage(session_id).value if session_id in self._lexers else record.last_stage,
            "buffered_actuations": self.release_policy.pending_actuation_count(session_id),
            "emitted_events": [e.to_dict() for e in events],
            "committed_steps": [c.to_dict() for c in committed],
            "fault_summary": summary.to_dict(),
            "faults": [f.to_dict() for f in faults],
        }


def build_sample_ticket_frames(
    station_id: str = "ST-ZHONGWEI-01",
    ticket_prefix: str = "TK-ZW-01",
    include_interlock_fault: bool = True,
) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = [
        {
            "step_id": f"{ticket_prefix}-S01",
            "stage": "PREPARE",
            "tool": "inspect_pressure",
            "station_id": station_id,
            "station_name": "中卫压气站①号区🔧",
            "valve_id": "MV-IN-101",
            "upstream_mpa": 6.82,
            "downstream_mpa": 6.10,
            "remark": "进站干线压力巡检正常",
            "idem_key": f"{ticket_prefix}-s01",
        },
        {
            "step_id": f"{ticket_prefix}-S02",
            "stage": "DEPRESSURIZE",
            "tool": "open_bypass",
            "station_id": station_id,
            "station_name": "中卫压气站①号区🔧",
            "valve_id": "BV-101",
            "target_pos": "OPEN",
            "upstream_mpa": 6.82,
            "downstream_mpa": 6.10,
            "idem_key": f"{ticket_prefix}-s02",
        },
    ]
    if include_interlock_fault:
        frames.append(
            {
                "step_id": f"{ticket_prefix}-S02X",
                "stage": "SWITCH",
                "tool": "open_main_valve",
                "station_id": station_id,
                "station_name": "中卫压气站①号区🔧",
                "valve_id": "MV-IN-101",
                "target_pos": "OPEN",
                "upstream_mpa": 6.82,
                "downstream_mpa": 6.10,
                "remark": "均压前强开主阀应被联锁拦截",
                "idem_key": f"{ticket_prefix}-s02x",
            }
        )
    frames.extend(
        [
            {
                "step_id": f"{ticket_prefix}-S03",
                "stage": "DEPRESSURIZE",
                "tool": "equalize_pressure",
                "station_id": station_id,
                "station_name": "中卫压气站①号区🔧",
                "valve_id": "BV-101",
                "upstream_mpa": 6.52,
                "downstream_mpa": 6.38,
                "idem_key": f"{ticket_prefix}-s03",
            },
            {
                "step_id": f"{ticket_prefix}-S04",
                "stage": "SWITCH",
                "tool": "open_main_valve",
                "station_id": station_id,
                "station_name": "中卫压气站①号区🔧",
                "valve_id": "MV-IN-101",
                "target_pos": "OPEN",
                "upstream_mpa": 6.52,
                "downstream_mpa": 6.38,
                "idem_key": f"{ticket_prefix}-s04",
            },
            {
                "step_id": f"{ticket_prefix}-S05",
                "stage": "SWITCH",
                "tool": "close_bypass",
                "station_id": station_id,
                "station_name": "中卫压气站①号区🔧",
                "valve_id": "BV-101",
                "target_pos": "CLOSED",
                "upstream_mpa": 6.48,
                "downstream_mpa": 6.45,
                "idem_key": f"{ticket_prefix}-s05",
            },
            {
                "step_id": f"{ticket_prefix}-S06",
                "stage": "VERIFY",
                "tool": "check_seal_sensor",
                "station_id": station_id,
                "station_name": "中卫压气站①号区🔧",
                "valve_id": "MV-IN-101",
                "leak_ppm": 1.4,
                "remark": "阀杆密封微漏检定合格",
                "idem_key": f"{ticket_prefix}-s06",
            },
            {
                "step_id": f"{ticket_prefix}-S07",
                "stage": "VERIFY",
                "tool": "sign_off_ticket",
                "station_id": station_id,
                "station_name": "中卫压气站①号区🔧",
                "operator": "王建国",
                "remark": "倒阀复核签认完成✅",
                "idem_key": f"{ticket_prefix}-s07",
            },
        ]
    )
    return frames


def encode_ndjson_stream(frames: list[dict[str, Any]], with_bom: bool = True) -> bytes:
    body = "".join(json.dumps(f, ensure_ascii=False, separators=(",", ":")) + "\n" for f in frames)
    raw = body.encode("utf-8")
    return (b"\xef\xbb\xbf" + raw) if with_bom else raw


def verify_chunk_invariance(payload: bytes, seed: int = 42) -> dict[str, Any]:
    """Feeds identical bytes in 1-byte, random 1..17-byte, and full-chunk modes and checks equality."""
    rng = random.Random(seed)
    modes = ("single_byte", "random_chunks", "whole_stream")
    signatures: dict[str, dict[str, Any]] = {}

    for mode in modes:
        with tempfile.TemporaryDirectory() as tmp:
            coord = SwitchingTicketCoordinator(Path(tmp) / f"{mode}.db")
            try:
                coord.open_session("inv-sess", "ST-ZHONGWEI-01", "SEG-W1")
                emitted: list[dict[str, Any]] = []
                faults: list[dict[str, Any]] = []
                if mode == "single_byte":
                    for i in range(len(payload)):
                        rep = coord.feed_bytes("inv-sess", payload[i : i + 1])
                        emitted.extend(e.to_dict() for e in rep.events)
                        faults.extend(_norm_fault(f) for f in rep.faults)
                elif mode == "random_chunks":
                    pos = 0
                    while pos < len(payload):
                        step = rng.randint(1, 17)
                        rep = coord.feed_bytes("inv-sess", payload[pos : pos + step])
                        emitted.extend(e.to_dict() for e in rep.events)
                        faults.extend(_norm_fault(f) for f in rep.faults)
                        pos += step
                else:
                    rep = coord.feed_bytes("inv-sess", payload)
                    emitted.extend(e.to_dict() for e in rep.events)
                    faults.extend(_norm_fault(f) for f in rep.faults)

                fin = coord.finish_session("inv-sess")
                emitted.extend(e.to_dict() for e in fin.events)
                faults.extend(_norm_fault(f) for f in fin.faults)
                snap = coord.ledger.get_valve_snapshot("ST-ZHONGWEI-01")
                signatures[mode] = {
                    "events": emitted,
                    "faults": faults,
                    "valve_positions": snap.valve_positions,
                    "state_revision": snap.state_revision,
                }
            finally:
                coord.close()

    equal = (
        signatures["single_byte"] == signatures["random_chunks"]
        and signatures["single_byte"] == signatures["whole_stream"]
    )
    return {
        "invariance_verified": equal,
        "event_count": len(signatures["whole_stream"]["events"]),
        "fault_count": len(signatures["whole_stream"]["faults"]),
        "state_revision": signatures["whole_stream"]["state_revision"],
        "valve_positions": signatures["whole_stream"]["valve_positions"],
    }


def _norm_fault(fault: QuarantinedFault) -> dict[str, Any]:
    return {
        "category": fault.category.value,
        "fault_code": fault.fault_code,
        "detail": fault.detail,
        "line_no": fault.line_no,
        "byte_offset": fault.byte_offset,
        "directive": fault.directive.value,
    }
