from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gas_valve_ticket.compressor_pipe_intake.contracts import (
    IntakeBackpressureError,
    IntakeConfig,
    IntakeSessionError,
)
from gas_valve_ticket.compressor_pipe_intake.service import CompressorPipeIntake
from gas_valve_ticket.station_ticket_ledger.contracts import InterlockMatrixVersion, SessionStatus
from gas_valve_ticket.station_ticket_ledger.service import StationTicketLedger


class TestCompressorPipeIntake(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ledger = StationTicketLedger(Path(self._tmp.name) / "intake.db")
        matrix = InterlockMatrixVersion(
            station_id="ST-YULIN-02",
            version_id="IMX-YL-01",
            revision_seq=1,
            max_diff_pressure_mpa=0.35,
            min_pipe_pressure_mpa=1.2,
            max_pipe_pressure_mpa=10.5,
            vent_max_upstream_mpa=0.85,
            bypass_pairs={"MV-IN-201": "BV-201"},
            vent_isolation_map={"VV-203": ["MV-IN-201"]},
            allowed_valves=("MV-IN-201", "BV-201", "VV-203"),
        )
        self.ledger.bootstrap_station(matrix, {"MV-IN-201": "CLOSED", "BV-201": "CLOSED", "VV-203": "CLOSED"})

    def tearDown(self) -> None:
        self.ledger.close()
        self._tmp.cleanup()

    def test_open_stream_binds_active_matrix_version_and_isolates_sessions(self) -> None:
        intake = CompressorPipeIntake(self.ledger)
        b1 = intake.open_stream("pipe-s1", "ST-YULIN-02", "SEG-NORTH")
        b2 = intake.open_stream("pipe-s2", "ST-YULIN-02", "SEG-SOUTH")
        self.assertEqual(b1.matrix_version, "IMX-YL-01")
        self.assertEqual(b2.matrix_version, "IMX-YL-01")

        # Partial write on pipe-s1 does not leak into pipe-s2
        r1 = intake.ingest_chunk("pipe-s1", b'{"step_id":"A1"')
        r2 = intake.ingest_chunk("pipe-s2", b'{"step_id":"B1"}\n')
        self.assertEqual(len(r1.lines), 0)
        self.assertEqual(len(r2.lines), 1)
        self.assertEqual(r2.lines[0].text, '{"step_id":"B1"}')

        r1_done = intake.ingest_chunk("pipe-s1", b',"ok":true}\n')
        self.assertEqual(len(r1_done.lines), 1)
        self.assertEqual(r1_done.lines[0].text, '{"step_id":"A1","ok":true}')

    def test_per_session_stage_backpressure_enforced(self) -> None:
        intake = CompressorPipeIntake(
            self.ledger,
            IntakeConfig(max_session_buffer_bytes=128, max_line_bytes=128, max_global_pending_bytes=256),
        )
        intake.open_stream("bp-1", "ST-YULIN-02", "SEG-1")
        intake.stage_chunk("bp-1", b"x" * 100)
        with self.assertRaises(IntakeBackpressureError):
            intake.stage_chunk("bp-1", b"y" * 40)
        self.assertEqual(intake.get_binding("bp-1").staged_bytes, 100)

    def test_global_backpressure_and_eviction_reclaims_quota(self) -> None:
        intake = CompressorPipeIntake(
            self.ledger,
            IntakeConfig(max_session_buffer_bytes=160, max_line_bytes=160, max_global_pending_bytes=200),
        )
        intake.open_stream("g-1", "ST-YULIN-02", "SEG-1")
        intake.open_stream("g-2", "ST-YULIN-02", "SEG-2")
        intake.stage_chunk("g-1", b"a" * 120)
        with self.assertRaises(IntakeBackpressureError):
            intake.stage_chunk("g-2", b"b" * 100)

        reclaimed = intake.evict_session("g-1", mark_aborted=True)
        self.assertEqual(reclaimed, 120)
        self.assertEqual(self.ledger.get_session("g-1").status, SessionStatus.ABORTED)
        binding = intake.stage_chunk("g-2", b"b" * 100)
        self.assertEqual(binding.staged_bytes, 100)

    def test_stage_then_drain_and_finish_stream(self) -> None:
        intake = CompressorPipeIntake(self.ledger)
        intake.open_stream("drain-1", "ST-YULIN-02", "SEG-1")
        intake.stage_chunk("drain-1", b'\xef\xbb\xbf{"k":1}\n{"k":')
        batch1 = intake.drain_staged("drain-1")
        self.assertTrue(batch1.bom_detected)
        self.assertEqual(len(batch1.lines), 1)
        self.assertGreater(batch1.pending_bytes, 0)

        intake.stage_chunk("drain-1", b"2}")
        fin = intake.finish_stream("drain-1")
        self.assertEqual(len(fin.lines), 1)
        self.assertEqual(fin.lines[0].text, '{"k":2}')
        self.assertFalse(fin.lines[0].terminated_by_newline)
        self.assertTrue(intake.get_binding("drain-1").closed)

    def test_max_active_sessions_limit_blocks_excess(self) -> None:
        intake = CompressorPipeIntake(self.ledger, IntakeConfig(max_active_sessions=2))
        intake.open_stream("s1", "ST-YULIN-02", "SEG-1")
        intake.open_stream("s2", "ST-YULIN-02", "SEG-2")
        with self.assertRaises(IntakeBackpressureError):
            intake.open_stream("s3", "ST-YULIN-02", "SEG-3")

    def test_duplicate_or_closed_session_raises_intake_error(self) -> None:
        intake = CompressorPipeIntake(self.ledger)
        intake.open_stream("dup-1", "ST-YULIN-02", "SEG-1")
        with self.assertRaises(IntakeSessionError):
            intake.open_stream("dup-1", "ST-YULIN-02", "SEG-1")
        intake.finish_stream("dup-1")
        with self.assertRaises(IntakeSessionError):
            intake.ingest_chunk("dup-1", b"{}\n")


if __name__ == "__main__":
    unittest.main()
