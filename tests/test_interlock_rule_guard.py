from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gas_valve_ticket.interlock_rule_guard.contracts import (
    InterlockCheckRequest,
    InterlockViolationCode,
)
from gas_valve_ticket.interlock_rule_guard.service import InterlockRuleGuard
from gas_valve_ticket.station_ticket_ledger.contracts import InterlockMatrixVersion
from gas_valve_ticket.station_ticket_ledger.service import StationTicketLedger


class TestInterlockRuleGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ledger = StationTicketLedger(Path(self._tmp.name) / "guard.db")
        self.matrix = InterlockMatrixVersion(
            station_id="ST-ZHONGWEI-01",
            version_id="IMX-2026.01",
            revision_seq=1,
            max_diff_pressure_mpa=0.35,
            min_pipe_pressure_mpa=1.2,
            max_pipe_pressure_mpa=10.5,
            vent_max_upstream_mpa=0.85,
            bypass_pairs={"MV-IN-101": "BV-101"},
            vent_isolation_map={"VV-103": ["MV-IN-101", "MV-OUT-102"]},
            allowed_valves=("MV-IN-101", "MV-OUT-102", "BV-101", "VV-103", "SDV-105"),
        )
        self.ledger.bootstrap_station(
            self.matrix,
            {
                "MV-IN-101": "CLOSED",
                "MV-OUT-102": "CLOSED",
                "BV-101": "CLOSED",
                "VV-103": "CLOSED",
                "SDV-105": "LOCKED_OPEN",
            },
        )
        self.guard = InterlockRuleGuard(self.ledger)

    def tearDown(self) -> None:
        self.ledger.close()
        self._tmp.cleanup()

    def test_open_main_valve_blocked_until_bypass_open_and_diff_within_limit(self) -> None:
        # 1. Bypass still CLOSED
        res_closed = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="open_main_valve",
                valve_id="MV-IN-101",
                target_pos="OPEN",
                upstream_mpa=6.5,
                downstream_mpa=6.4,
            )
        )
        self.assertFalse(res_closed.allowed)
        self.assertEqual(res_closed.violation_code, InterlockViolationCode.BYPASS_NOT_OPEN)

        # Open BV-101 in ledger
        self.ledger.open_session("g-sess", "ST-ZHONGWEI-01", "SEG-1")
        self.ledger.commit_valve_step(
            session_id="g-sess",
            step_id="S1",
            idempotency_key="k1",
            tool="open_bypass",
            valve_id="BV-101",
            target_pos="OPEN",
            expected_revision=1,
            matrix_version="IMX-2026.01",
            next_stage="DEPRESSURIZE",
            payload={},
        )

        # 2. Bypass OPEN but differential 0.70 > 0.35 MPa
        res_diff = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="open_main_valve",
                valve_id="MV-IN-101",
                target_pos="OPEN",
                upstream_mpa=6.8,
                downstream_mpa=6.1,
            )
        )
        self.assertFalse(res_diff.allowed)
        self.assertEqual(res_diff.violation_code, InterlockViolationCode.DIFF_PRESSURE_EXCEEDED)

        # 3. Bypass OPEN and differential 0.14 <= 0.35 MPa -> allowed
        res_ok = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="open_main_valve",
                valve_id="MV-IN-101",
                target_pos="OPEN",
                upstream_mpa=6.52,
                downstream_mpa=6.38,
            )
        )
        self.assertTrue(res_ok.allowed)
        self.assertAlmostEqual(res_ok.evaluated_diff_mpa or 0.0, 0.14)

    def test_unknown_valve_and_locked_valve_rejected(self) -> None:
        res_unk = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="open_bypass",
                valve_id="BV-999",
                target_pos="OPEN",
            )
        )
        self.assertEqual(res_unk.violation_code, InterlockViolationCode.UNKNOWN_VALVE)

        res_lock = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="close_main_valve",
                valve_id="SDV-105",
                target_pos="CLOSED",
            )
        )
        self.assertEqual(res_lock.violation_code, InterlockViolationCode.VALVE_LOCKED)

    def test_pressure_envelope_bounds_checked(self) -> None:
        res_over = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="inspect_pressure",
                valve_id="MV-IN-101",
                upstream_mpa=11.4,
                downstream_mpa=6.0,
            )
        )
        self.assertFalse(res_over.allowed)
        self.assertEqual(res_over.violation_code, InterlockViolationCode.PRESSURE_OUT_OF_RANGE)

        res_low = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="inspect_pressure",
                valve_id="MV-IN-101",
                upstream_mpa=0.4,
                downstream_mpa=6.0,
            )
        )
        self.assertEqual(res_low.violation_code, InterlockViolationCode.PRESSURE_OUT_OF_RANGE)

    def test_vent_isolation_and_residual_pressure_interlock(self) -> None:
        # Both MV-IN-101 and MV-OUT-102 CLOSED, residual 0.65 <= 0.85 -> allowed
        ok_vent = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="vent_segment",
                valve_id="VV-103",
                target_pos="OPEN",
                upstream_mpa=0.65,
            )
        )
        self.assertTrue(ok_vent.allowed)

        # Residual pressure too high (2.1 > 0.85)
        high_vent = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="vent_segment",
                valve_id="VV-103",
                target_pos="OPEN",
                upstream_mpa=2.1,
            )
        )
        self.assertEqual(high_vent.violation_code, InterlockViolationCode.VENT_PRESSURE_TOO_HIGH)

        # Open MV-OUT-102 -> vent must fail isolation check
        self.ledger.open_session("v-sess", "ST-ZHONGWEI-01", "SEG-1")
        self.ledger.commit_valve_step(
            session_id="v-sess",
            step_id="S1",
            idempotency_key="v1",
            tool="open_main_valve",
            valve_id="MV-OUT-102",
            target_pos="OPEN",
            expected_revision=1,
            matrix_version="IMX-2026.01",
            next_stage="SWITCH",
            payload={},
        )
        breach = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="vent_segment",
                valve_id="VV-103",
                target_pos="OPEN",
                upstream_mpa=0.5,
            )
        )
        self.assertEqual(breach.violation_code, InterlockViolationCode.VENT_ISOLATION_BREACH)

    def test_matrix_version_mismatch_denied(self) -> None:
        res = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-OLD-00",
                tool="open_bypass",
                valve_id="BV-101",
                target_pos="OPEN",
            )
        )
        self.assertFalse(res.allowed)
        self.assertEqual(res.violation_code, InterlockViolationCode.MATRIX_VERSION_MISMATCH)

    def test_signoff_requires_operator_and_lock_requires_locked_target(self) -> None:
        bad_sign = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="sign_off_ticket",
                operator="   ",
            )
        )
        self.assertEqual(bad_sign.violation_code, InterlockViolationCode.MISSING_REQUIRED_FIELD)

        bad_lock = self.guard.evaluate(
            InterlockCheckRequest(
                station_id="ST-ZHONGWEI-01",
                matrix_version="IMX-2026.01",
                tool="lock_valve_group",
                valve_id="MV-IN-101",
                target_pos="OPEN",
            )
        )
        self.assertEqual(bad_lock.violation_code, InterlockViolationCode.INVALID_TARGET_POSITION)


if __name__ == "__main__":
    unittest.main()
