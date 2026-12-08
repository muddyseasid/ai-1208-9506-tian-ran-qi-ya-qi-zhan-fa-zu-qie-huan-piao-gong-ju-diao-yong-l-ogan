from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gas_valve_ticket.station_ticket_ledger.contracts import (
    InterlockMatrixVersion,
    MatrixNotFoundError,
    OptimisticLockError,
    SessionStatus,
    ValvePosition,
)
from gas_valve_ticket.station_ticket_ledger.service import StationTicketLedger


def _make_matrix(
    station_id: str = "ST-ZHONGWEI-01",
    version_id: str = "IMX-2026.01",
    max_diff: float = 0.35,
    revision_seq: int = 1,
) -> InterlockMatrixVersion:
    return InterlockMatrixVersion(
        station_id=station_id,
        version_id=version_id,
        revision_seq=revision_seq,
        max_diff_pressure_mpa=max_diff,
        min_pipe_pressure_mpa=1.2,
        max_pipe_pressure_mpa=10.5,
        vent_max_upstream_mpa=0.85,
        bypass_pairs={"MV-IN-101": "BV-101", "MV-OUT-102": "BV-102"},
        vent_isolation_map={"VV-103": ["MV-IN-101", "MV-OUT-102"]},
        allowed_valves=("MV-IN-101", "MV-OUT-102", "BV-101", "BV-102", "VV-103"),
        is_active=True,
    )


class TestStationTicketLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ledger.db"
        self.ledger = StationTicketLedger(self.db_path)
        self.initial_valves = {
            "MV-IN-101": "CLOSED",
            "MV-OUT-102": "CLOSED",
            "BV-101": "CLOSED",
            "BV-102": "CLOSED",
            "VV-103": "CLOSED",
        }
        self.ledger.bootstrap_station(_make_matrix(), self.initial_valves)

    def tearDown(self) -> None:
        self.ledger.close()
        self._tmp.cleanup()

    def test_bootstrap_idempotent_and_wal_snapshot(self) -> None:
        snap1 = self.ledger.get_valve_snapshot("ST-ZHONGWEI-01")
        snap2 = self.ledger.bootstrap_station(_make_matrix(), self.initial_valves)
        self.assertEqual(snap1.state_revision, 1)
        self.assertEqual(snap2.state_revision, 1)
        self.assertEqual(snap1.active_matrix_version, "IMX-2026.01")
        self.assertEqual(snap1.valve_positions["BV-101"], ValvePosition.CLOSED.value)

    def test_optimistic_lock_rejects_stale_revision_and_deduplicates_idempotency(self) -> None:
        self.ledger.open_session("sess-a", "ST-ZHONGWEI-01", "SEG-1")
        self.ledger.open_session("sess-b", "ST-ZHONGWEI-01", "SEG-2")

        receipt1 = self.ledger.commit_valve_step(
            session_id="sess-a",
            step_id="S01",
            idempotency_key="idem-a-1",
            tool="open_bypass",
            valve_id="BV-101",
            target_pos="OPEN",
            expected_revision=1,
            matrix_version="IMX-2026.01",
            next_stage="DEPRESSURIZE",
            payload={"stage": "DEPRESSURIZE"},
        )
        self.assertFalse(receipt1.deduplicated)
        self.assertEqual(receipt1.state_revision, 2)

        # Retry with identical idempotency key deduplicates without bumping revision
        replay = self.ledger.commit_valve_step(
            session_id="sess-a",
            step_id="S01",
            idempotency_key="idem-a-1",
            tool="open_bypass",
            valve_id="BV-101",
            target_pos="OPEN",
            expected_revision=1,
            matrix_version="IMX-2026.01",
            next_stage="DEPRESSURIZE",
            payload={"stage": "DEPRESSURIZE"},
        )
        self.assertTrue(replay.deduplicated)
        self.assertEqual(replay.state_revision, 2)

        # Concurrent session writing with stale revision=1 must be rejected
        with self.assertRaises(OptimisticLockError):
            self.ledger.commit_valve_step(
                session_id="sess-b",
                step_id="S01",
                idempotency_key="idem-b-1",
                tool="open_bypass",
                valve_id="BV-102",
                target_pos="OPEN",
                expected_revision=1,
                matrix_version="IMX-2026.01",
                next_stage="DEPRESSURIZE",
                payload={"stage": "DEPRESSURIZE"},
            )

        snap = self.ledger.get_valve_snapshot("ST-ZHONGWEI-01")
        self.assertEqual(snap.state_revision, 2)
        self.assertEqual(snap.valve_positions["BV-101"], "OPEN")
        self.assertEqual(snap.valve_positions["BV-102"], "CLOSED")

    def test_publish_and_rollback_matrix_version_invalidates_stale_sessions(self) -> None:
        self.ledger.open_session("sess-v1", "ST-ZHONGWEI-01", "SEG-1")
        v2, invalidated_on_pub = self.ledger.publish_matrix_version(
            _make_matrix(version_id="IMX-2026.02", max_diff=0.25, revision_seq=2)
        )
        self.assertEqual(v2.version_id, "IMX-2026.02")
        self.assertEqual(invalidated_on_pub, ["sess-v1"])
        self.assertEqual(self.ledger.get_session("sess-v1").status, SessionStatus.STALE_INVALIDATED)

        self.ledger.open_session("sess-v2", "ST-ZHONGWEI-01", "SEG-2")
        restored, invalidated_on_rb = self.ledger.rollback_matrix_version("ST-ZHONGWEI-01", "IMX-2026.01")
        self.assertEqual(restored.version_id, "IMX-2026.01")
        self.assertEqual(invalidated_on_rb, ["sess-v2"])
        self.assertEqual(self.ledger.get_session("sess-v2").status, SessionStatus.STALE_INVALIDATED)
        self.assertEqual(self.ledger.get_active_matrix("ST-ZHONGWEI-01").version_id, "IMX-2026.01")

    def test_stale_session_cannot_commit_after_matrix_switch(self) -> None:
        self.ledger.open_session("sess-old", "ST-ZHONGWEI-01", "SEG-1")
        self.ledger.publish_matrix_version(_make_matrix(version_id="IMX-2026.02", max_diff=0.20, revision_seq=2))
        with self.assertRaises(OptimisticLockError):
            self.ledger.commit_valve_step(
                session_id="sess-old",
                step_id="S01",
                idempotency_key="old-1",
                tool="open_bypass",
                valve_id="BV-101",
                target_pos="OPEN",
                expected_revision=1,
                matrix_version="IMX-2026.01",
                next_stage="DEPRESSURIZE",
                payload={},
            )

    def test_record_and_query_fault_audit_entries(self) -> None:
        self.ledger.open_session("sess-flt", "ST-ZHONGWEI-01", "SEG-1")
        entry = self.ledger.record_fault(
            session_id="sess-flt",
            station_id="ST-ZHONGWEI-01",
            fault_code="DIFF_PRESSURE_EXCEEDED",
            detail="diff 0.72 > 0.35",
            line_no=3,
            byte_offset=210,
            raw_excerpt="step=S03",
            matrix_version="IMX-2026.01",
        )
        self.assertGreaterEqual(entry.fault_id, 1)
        faults = self.ledger.list_faults(session_id="sess-flt")
        self.assertEqual(len(faults), 1)
        self.assertEqual(faults[0].fault_code, "DIFF_PRESSURE_EXCEEDED")
        self.assertEqual(self.ledger.get_session("sess-flt").quarantined_faults, 1)

    def test_sign_off_marks_session_closed_and_missing_version_raises(self) -> None:
        self.ledger.open_session("sess-close", "ST-ZHONGWEI-01", "SEG-1")
        receipt = self.ledger.commit_valve_step(
            session_id="sess-close",
            step_id="S99",
            idempotency_key="sign-99",
            tool="sign_off_ticket",
            valve_id=None,
            target_pos=None,
            expected_revision=1,
            matrix_version="IMX-2026.01",
            next_stage="CLOSED",
            payload={"operator": "王建国"},
            mark_signed_off=True,
        )
        self.assertEqual(receipt.state_revision, 2)
        self.assertEqual(self.ledger.get_session("sess-close").status, SessionStatus.SIGNED_OFF)
        with self.assertRaises(MatrixNotFoundError):
            self.ledger.rollback_matrix_version("ST-ZHONGWEI-01", "IMX-NONEXISTENT")


if __name__ == "__main__":
    unittest.main()
