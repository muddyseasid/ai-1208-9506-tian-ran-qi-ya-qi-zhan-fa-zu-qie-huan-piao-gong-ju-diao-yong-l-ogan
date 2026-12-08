from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gas_valve_ticket.interlock_fault_bay.contracts import FaultCategory, RecoveryDirective
from gas_valve_ticket.interlock_fault_bay.service import InterlockFaultBay
from gas_valve_ticket.interlock_rule_guard.contracts import InterlockViolationCode
from gas_valve_ticket.station_ticket_ledger.contracts import InterlockMatrixVersion
from gas_valve_ticket.station_ticket_ledger.service import StationTicketLedger
from gas_valve_ticket.valve_sequence_fsm.contracts import (
    FsmRejectionCode,
    SwitchingStepIntent,
    TicketStage,
)


def _sample_intent(session_id: str = "fb-sess", step_id: str = "S03", valve_id: str = "MV-IN-101") -> SwitchingStepIntent:
    return SwitchingStepIntent(
        session_id=session_id,
        step_id=step_id,
        stage=TicketStage.SWITCH,
        tool="open_main_valve",
        station_id="ST-ZHONGWEI-01",
        station_name="中卫压气站",
        valve_id=valve_id,
        target_pos="OPEN",
        upstream_mpa=6.8,
        downstream_mpa=6.0,
        leak_ppm=None,
        operator=None,
        remark=None,
        idempotency_key=f"{session_id}:{step_id}",
        line_no=4,
        byte_start=120,
        byte_end=220,
        char_start=100,
        char_end=180,
    )


class TestInterlockFaultBay(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ledger = StationTicketLedger(Path(self._tmp.name) / "fault_bay.db")
        matrix = InterlockMatrixVersion(
            station_id="ST-ZHONGWEI-01",
            version_id="IMX-2026.01",
            revision_seq=1,
            max_diff_pressure_mpa=0.35,
            min_pipe_pressure_mpa=1.2,
            max_pipe_pressure_mpa=10.5,
            vent_max_upstream_mpa=0.85,
            bypass_pairs={"MV-IN-101": "BV-101"},
            vent_isolation_map={"VV-103": ["MV-IN-101"]},
            allowed_valves=("MV-IN-101", "BV-101", "VV-103"),
        )
        self.ledger.bootstrap_station(matrix, {"MV-IN-101": "CLOSED", "BV-101": "CLOSED", "VV-103": "CLOSED"})
        self.ledger.open_session("fb-sess", "ST-ZHONGWEI-01", "SEG-1")
        self.bay = InterlockFaultBay(self.ledger)

    def tearDown(self) -> None:
        self.ledger.close()
        self._tmp.cleanup()

    def test_lexical_and_encoding_faults_return_resync_directive(self) -> None:
        f_utf = self.bay.isolate_fault(
            session_id="fb-sess",
            station_id="ST-ZHONGWEI-01",
            category=FaultCategory.ENCODING,
            fault_code="INVALID_UTF8_SEQUENCE",
            detail="bad continuation byte",
            line_no=2,
            byte_offset=42,
            raw_excerpt="fffe80",
            matrix_version="IMX-2026.01",
        )
        f_lex = self.bay.isolate_fault(
            session_id="fb-sess",
            station_id="ST-ZHONGWEI-01",
            category=FaultCategory.LEXICAL,
            fault_code="UNCLOSED_JSON_FRAME",
            detail="missing closing brace",
            line_no=3,
            byte_offset=88,
            raw_excerpt='{"step_id":"X"',
            matrix_version="IMX-2026.01",
        )
        self.assertEqual(f_utf.directive, RecoveryDirective.RESYNC_NEXT_LINE)
        self.assertEqual(f_lex.directive, RecoveryDirective.RESYNC_NEXT_LINE)
        self.assertTrue(self.bay.summarize_session("fb-sess").stream_usable)

    def test_gb18030_fallback_classified_as_warning_only(self) -> None:
        warn = self.bay.isolate_fault(
            session_id="fb-sess",
            station_id="ST-ZHONGWEI-01",
            category=FaultCategory.ENCODING,
            fault_code="GB18030_FALLBACK_USED",
            detail="legacy terminal line decoded with gb18030",
            line_no=1,
            byte_offset=0,
            raw_excerpt="c9cfd3ce",
            matrix_version="IMX-2026.01",
        )
        self.assertEqual(warn.directive, RecoveryDirective.RECORD_WARNING_CONTINUE)
        self.assertTrue(self.bay.summarize_session("fb-sess").stream_usable)

    def test_interlock_violation_isolated_and_persisted_to_wal(self) -> None:
        rec = self.bay.isolate_interlock_violation(
            intent=_sample_intent(valve_id="UNKNOWN-99"),
            code=InterlockViolationCode.UNKNOWN_VALVE,
            detail="valve UNKNOWN-99 not in whitelist",
            matrix_version="IMX-2026.01",
        )
        self.assertEqual(rec.category, FaultCategory.INTERLOCK)
        self.assertEqual(rec.directive, RecoveryDirective.DROP_FRAME_CONTINUE)
        persisted = self.ledger.list_faults(session_id="fb-sess")
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0].fault_code, "UNKNOWN_VALVE")

    def test_fsm_rejection_isolated_preserving_stream_usability(self) -> None:
        rec = self.bay.isolate_fsm_rejection(
            session_id="fb-sess",
            station_id="ST-ZHONGWEI-01",
            code=FsmRejectionCode.ILLEGAL_STAGE_TRANSITION,
            detail="PREPARE -> SWITCH forbidden",
            line_no=5,
            byte_offset=200,
            raw_excerpt="step=S05",
            matrix_version="IMX-2026.01",
        )
        self.assertEqual(rec.category, FaultCategory.SEQUENCE_FSM)
        self.assertEqual(rec.directive, RecoveryDirective.DROP_FRAME_CONTINUE)
        summary = self.bay.summarize_session("fb-sess")
        self.assertTrue(summary.stream_usable)
        self.assertEqual(summary.by_code["ILLEGAL_STAGE_TRANSITION"], 1)

    def test_quarantine_stale_intents_halts_stale_session_commits(self) -> None:
        stale = [_sample_intent(step_id="S03"), _sample_intent(step_id="S04")]
        quarantined = self.bay.quarantine_stale_intents(
            session_id="fb-sess",
            station_id="ST-ZHONGWEI-01",
            stale_intents=stale,
            stale_version="IMX-2026.01",
            active_version="IMX-2026.02",
        )
        self.assertEqual(len(quarantined), 2)
        self.assertEqual(quarantined[0].category, FaultCategory.VERSION_DRIFT)
        self.assertEqual(quarantined[0].directive, RecoveryDirective.QUARANTINE_PENDING_AND_HALT_COMMITS)
        summary = self.bay.summarize_session("fb-sess")
        self.assertFalse(summary.stream_usable)
        self.assertEqual(summary.by_code["STALE_MATRIX_VERSION"], 2)

    def test_session_fault_summary_counts_multiple_categories(self) -> None:
        self.bay.isolate_interlock_violation(
            intent=_sample_intent(step_id="S01"),
            code=InterlockViolationCode.DIFF_PRESSURE_EXCEEDED,
            detail="diff too high",
            matrix_version="IMX-2026.01",
        )
        self.bay.isolate_fault(
            session_id="fb-sess",
            station_id="ST-ZHONGWEI-01",
            category=FaultCategory.LEXICAL,
            fault_code="TRUNCATED_EOF_FRAME",
            detail="eof cut",
            line_no=9,
            byte_offset=512,
            raw_excerpt='{"step_id":',
            matrix_version="IMX-2026.01",
        )
        summary = self.bay.summarize_session("fb-sess")
        self.assertEqual(summary.total_faults, 2)
        self.assertEqual(summary.by_category["INTERLOCK"], 1)
        self.assertEqual(summary.by_category["LEXICAL"], 1)
        self.assertEqual(len(self.bay.list_session_faults("fb-sess")), 2)


if __name__ == "__main__":
    unittest.main()
