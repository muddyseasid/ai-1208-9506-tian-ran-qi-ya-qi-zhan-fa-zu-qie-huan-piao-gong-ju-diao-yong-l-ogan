from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gas_valve_ticket.coordinator import (
    SwitchingTicketCoordinator,
    build_sample_ticket_frames,
    encode_ndjson_stream,
    verify_chunk_invariance,
)
from gas_valve_ticket.interlock_fault_bay.service import InterlockFaultBay
from gas_valve_ticket.interlock_rule_guard.service import InterlockRuleGuard
from gas_valve_ticket.ndjson_char_lexer.contracts import ParsedJsonFrame
from gas_valve_ticket.station_ticket_ledger.contracts import InterlockMatrixVersion
from gas_valve_ticket.station_ticket_ledger.service import StationTicketLedger
from gas_valve_ticket.step_release_policy.contracts import ReleaseDecision, ReleaseLane
from gas_valve_ticket.step_release_policy.service import StepReleasePolicy
from gas_valve_ticket.valve_sequence_fsm.service import ValveSequenceFsm


def _pframe(line_no: int, payload: dict) -> ParsedJsonFrame:
    return ParsedJsonFrame(
        line_no=line_no,
        payload=payload,
        char_start=line_no * 30,
        char_end=line_no * 30 + 25,
        byte_start=line_no * 40,
        byte_end=line_no * 40 + 35,
    )


class TestStepReleasePolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "policy.db"
        self.ledger = StationTicketLedger(self.db_path)
        self.matrix_v1 = InterlockMatrixVersion(
            station_id="ST-ZHONGWEI-01",
            version_id="IMX-2026.01",
            revision_seq=1,
            max_diff_pressure_mpa=0.35,
            min_pipe_pressure_mpa=1.2,
            max_pipe_pressure_mpa=10.5,
            vent_max_upstream_mpa=0.85,
            bypass_pairs={"MV-IN-101": "BV-101", "MV-OUT-102": "BV-102"},
            vent_isolation_map={"VV-103": ["MV-IN-101", "MV-OUT-102"]},
            allowed_valves=("MV-IN-101", "MV-OUT-102", "BV-101", "BV-102", "VV-103"),
        )
        self.ledger.bootstrap_station(
            self.matrix_v1,
            {
                "MV-IN-101": "CLOSED",
                "MV-OUT-102": "CLOSED",
                "BV-101": "CLOSED",
                "BV-102": "CLOSED",
                "VV-103": "CLOSED",
            },
        )
        self.fsm = ValveSequenceFsm()
        self.guard = InterlockRuleGuard(self.ledger)
        self.bay = InterlockFaultBay(self.ledger)
        self.policy = StepReleasePolicy(self.ledger, self.fsm, self.guard, self.bay)

    def tearDown(self) -> None:
        self.ledger.close()
        self._tmp.cleanup()

    def _open(self, sid: str, staged: bool = False) -> str:
        rec = self.ledger.open_session(sid, "ST-ZHONGWEI-01", "SEG-1")
        self.fsm.register_session(sid, rec.station_id, rec.matrix_version)
        self.policy.register_session(sid, rec.station_id, rec.matrix_version, staged_mode=staged)
        return rec.matrix_version

    def test_early_inspection_emits_immediately_while_staged_actuation_buffers(self) -> None:
        self._open("p-staged", staged=True)
        out_insp = self.policy.process_frame(
            "p-staged",
            _pframe(
                1,
                {
                    "step_id": "S1",
                    "stage": "PREPARE",
                    "tool": "inspect_pressure",
                    "valve_id": "MV-IN-101",
                    "upstream_mpa": 6.6,
                    "downstream_mpa": 6.1,
                },
            ),
        )
        self.assertEqual(len(out_insp.events), 1)
        self.assertEqual(out_insp.events[0].lane, ReleaseLane.EARLY_INSPECTION)
        self.assertEqual(out_insp.events[0].decision, ReleaseDecision.EMITTED)
        self.assertEqual(self.ledger.get_valve_snapshot("ST-ZHONGWEI-01").state_revision, 1)

        out_act = self.policy.process_frame(
            "p-staged",
            _pframe(
                2,
                {
                    "step_id": "S2",
                    "stage": "DEPRESSURIZE",
                    "tool": "open_bypass",
                    "valve_id": "BV-101",
                    "target_pos": "OPEN",
                    "upstream_mpa": 6.6,
                    "downstream_mpa": 6.1,
                },
            ),
        )
        self.assertEqual(len(out_act.events), 0)
        self.assertEqual(out_act.buffered_count, 1)
        self.assertEqual(self.ledger.get_valve_snapshot("ST-ZHONGWEI-01").valve_positions["BV-101"], "CLOSED")

        flushed = self.policy.flush_pending_actuations("p-staged")
        self.assertEqual(len(flushed.events), 1)
        self.assertEqual(flushed.events[0].lane, ReleaseLane.INTERLOCK_COMMITTED)
        self.assertEqual(self.ledger.get_valve_snapshot("ST-ZHONGWEI-01").valve_positions["BV-101"], "OPEN")

    def test_matrix_rollback_quarantines_stale_buffered_actuations(self) -> None:
        v2 = InterlockMatrixVersion(
            station_id="ST-ZHONGWEI-01",
            version_id="IMX-2026.02",
            revision_seq=2,
            max_diff_pressure_mpa=0.25,
            min_pipe_pressure_mpa=1.2,
            max_pipe_pressure_mpa=10.5,
            vent_max_upstream_mpa=0.85,
            bypass_pairs={"MV-IN-101": "BV-101", "MV-OUT-102": "BV-102"},
            vent_isolation_map={"VV-103": ["MV-IN-101", "MV-OUT-102"]},
            allowed_valves=("MV-IN-101", "MV-OUT-102", "BV-101", "BV-102", "VV-103"),
        )
        self.ledger.publish_matrix_version(v2)
        ver = self._open("p-v2", staged=True)
        self.assertEqual(ver, "IMX-2026.02")

        self.policy.process_frame(
            "p-v2",
            _pframe(1, {"step_id": "S1", "stage": "PREPARE", "tool": "inspect_pressure", "valve_id": "MV-IN-101", "upstream_mpa": 6.5, "downstream_mpa": 6.3}),
        )
        self.policy.process_frame(
            "p-v2",
            _pframe(2, {"step_id": "S2", "stage": "DEPRESSURIZE", "tool": "open_bypass", "valve_id": "BV-101", "target_pos": "OPEN", "upstream_mpa": 6.5, "downstream_mpa": 6.3}),
        )
        self.assertEqual(self.policy.pending_actuation_count("p-v2"), 1)

        _, invalidated = self.ledger.rollback_matrix_version("ST-ZHONGWEI-01", "IMX-2026.01")
        quarantined = self.policy.invalidate_sessions_for_matrix_change("ST-ZHONGWEI-01", "IMX-2026.01", invalidated)
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].fault_code, "STALE_MATRIX_VERSION")
        self.assertEqual(self.policy.pending_actuation_count("p-v2"), 0)
        # Valve BV-101 must remain untouched (no dirty commit)
        self.assertEqual(self.ledger.get_valve_snapshot("ST-ZHONGWEI-01").valve_positions["BV-101"], "CLOSED")

    def test_idempotency_key_replay_deduplicates_without_mutating_state(self) -> None:
        self._open("p-idem", staged=False)
        self.policy.process_frame("p-idem", _pframe(1, {"step_id": "S1", "stage": "PREPARE", "tool": "inspect_pressure", "valve_id": "MV-IN-101"}))
        act_frame = _pframe(
            2,
            {
                "step_id": "S2",
                "stage": "DEPRESSURIZE",
                "tool": "open_bypass",
                "valve_id": "BV-101",
                "target_pos": "OPEN",
                "idem_key": "same-key-02",
            },
        )
        first = self.policy.process_frame("p-idem", act_frame)
        second = self.policy.process_frame("p-idem", act_frame)
        self.assertEqual(first.events[0].decision, ReleaseDecision.COMMITTED)
        self.assertFalse(first.events[0].deduplicated)
        self.assertEqual(second.events[0].decision, ReleaseDecision.DEDUPLICATED)
        self.assertTrue(second.events[0].deduplicated)
        self.assertEqual(self.ledger.get_valve_snapshot("ST-ZHONGWEI-01").state_revision, 2)

    def test_optimistic_lock_conflict_quarantined_cleanly(self) -> None:
        self._open("p-lock", staged=False)
        self.policy.process_frame("p-lock", _pframe(1, {"step_id": "S1", "stage": "PREPARE", "tool": "inspect_pressure", "valve_id": "MV-IN-101"}))
        # Request expects revision 99 while actual revision is 1
        out = self.policy.process_frame(
            "p-lock",
            _pframe(
                2,
                {
                    "step_id": "S2",
                    "stage": "DEPRESSURIZE",
                    "tool": "open_bypass",
                    "valve_id": "BV-101",
                    "target_pos": "OPEN",
                    "expected_revision": 99,
                },
            ),
        )
        self.assertEqual(len(out.events), 0)
        self.assertEqual(len(out.faults), 1)
        self.assertEqual(out.faults[0].fault_code, "OPTIMISTIC_LOCK_CONFLICT")
        self.assertEqual(self.ledger.get_valve_snapshot("ST-ZHONGWEI-01").valve_positions["BV-101"], "CLOSED")

    def test_interlock_rejection_does_not_block_subsequent_valid_steps(self) -> None:
        self._open("p-recov", staged=False)
        self.policy.process_frame("p-recov", _pframe(1, {"step_id": "S1", "stage": "PREPARE", "tool": "inspect_pressure", "valve_id": "MV-IN-101"}))
        self.policy.process_frame("p-recov", _pframe(2, {"step_id": "S2", "stage": "DEPRESSURIZE", "tool": "open_bypass", "valve_id": "BV-101"}))
        # High diff attempt rejected
        bad = self.policy.process_frame(
            "p-recov",
            _pframe(3, {"step_id": "S3", "stage": "SWITCH", "tool": "open_main_valve", "valve_id": "MV-IN-101", "upstream_mpa": 7.2, "downstream_mpa": 6.1}),
        )
        self.assertEqual(bad.faults[0].fault_code, "DIFF_PRESSURE_EXCEEDED")
        # Subsequent equalized open_main_valve succeeds
        good = self.policy.process_frame(
            "p-recov",
            _pframe(4, {"step_id": "S4", "stage": "SWITCH", "tool": "open_main_valve", "valve_id": "MV-IN-101", "upstream_mpa": 6.5, "downstream_mpa": 6.35}),
        )
        self.assertEqual(len(good.events), 1)
        self.assertEqual(good.events[0].decision, ReleaseDecision.COMMITTED)
        self.assertEqual(self.ledger.get_valve_snapshot("ST-ZHONGWEI-01").valve_positions["MV-IN-101"], "OPEN")

    def test_three_mode_chunk_split_invariance_end_to_end(self) -> None:
        frames = build_sample_ticket_frames(include_interlock_fault=True)
        payload = encode_ndjson_stream(frames, with_bom=True)
        result = verify_chunk_invariance(payload, seed=77)
        self.assertTrue(result["invariance_verified"])
        self.assertEqual(result["event_count"], 7)
        self.assertEqual(result["fault_count"], 1)
        self.assertEqual(result["valve_positions"]["MV-IN-101"], "OPEN")
        self.assertEqual(result["valve_positions"]["BV-101"], "CLOSED")


if __name__ == "__main__":
    unittest.main()
