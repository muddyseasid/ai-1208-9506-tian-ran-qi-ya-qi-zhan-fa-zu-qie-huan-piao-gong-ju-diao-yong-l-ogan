from __future__ import annotations

import unittest

from gas_valve_ticket.ndjson_char_lexer.contracts import ParsedJsonFrame
from gas_valve_ticket.valve_sequence_fsm.contracts import (
    FsmConfig,
    FsmRejectionCode,
    TicketStage,
)
from gas_valve_ticket.valve_sequence_fsm.service import ValveSequenceFsm


def _frame(line_no: int, payload: dict) -> ParsedJsonFrame:
    return ParsedJsonFrame(
        line_no=line_no,
        payload=payload,
        char_start=line_no * 40,
        char_end=line_no * 40 + 35,
        byte_start=line_no * 50,
        byte_end=line_no * 50 + 45,
    )


class TestValveSequenceFsm(unittest.TestCase):
    def setUp(self) -> None:
        self.fsm = ValveSequenceFsm(FsmConfig(max_steps_per_stage=6, max_repeat_same_tool=2))
        self.fsm.register_session("tk-1", "ST-ZHONGWEI-01", "IMX-2026.01")

    def test_valid_four_stage_progression_to_closed(self) -> None:
        steps = [
            ("S1", "PREPARE", "inspect_pressure", TicketStage.PREPARE),
            ("S2", "DEPRESSURIZE", "open_bypass", TicketStage.DEPRESSURIZE),
            ("S3", "SWITCH", "open_main_valve", TicketStage.SWITCH),
            ("S4", "VERIFY", "check_seal_sensor", TicketStage.VERIFY),
            ("S5", "VERIFY", "sign_off_ticket", TicketStage.CLOSED),
        ]
        for idx, (sid, stg, tool, expected_stage) in enumerate(steps, 1):
            res = self.fsm.preview_frame(
                "tk-1",
                _frame(idx, {"step_id": sid, "stage": stg, "tool": tool, "valve_id": "MV-IN-101"}),
                active_matrix_version="IMX-2026.01",
            )
            self.assertTrue(res.accepted, res.reason)
            self.assertEqual(res.next_stage, expected_stage)
            self.fsm.commit_transition(res)

        self.assertEqual(self.fsm.get_stage("tk-1"), TicketStage.CLOSED)
        # Further steps after CLOSED are rejected
        after = self.fsm.preview_frame(
            "tk-1",
            _frame(9, {"step_id": "S9", "stage": "VERIFY", "tool": "station_memo"}),
            active_matrix_version="IMX-2026.01",
        )
        self.assertFalse(after.accepted)
        self.assertEqual(after.rejection_code, FsmRejectionCode.TICKET_ALREADY_CLOSED)

    def test_illegal_stage_jump_and_backward_cycle_blocked(self) -> None:
        # Skipping PREPARE -> SWITCH directly from INIT or PREPARE must be rejected
        jump_init = self.fsm.preview_frame(
            "tk-1",
            _frame(1, {"step_id": "S1", "stage": "SWITCH", "tool": "open_main_valve"}),
        )
        self.assertFalse(jump_init.accepted)
        self.assertEqual(jump_init.rejection_code, FsmRejectionCode.ILLEGAL_STAGE_TRANSITION)

        prep = self.fsm.preview_frame(
            "tk-1",
            _frame(2, {"step_id": "S2", "stage": "PREPARE", "tool": "inspect_pressure"}),
        )
        self.fsm.commit_transition(prep)

        jump_switch = self.fsm.preview_frame(
            "tk-1",
            _frame(3, {"step_id": "S3", "stage": "SWITCH", "tool": "open_main_valve"}),
        )
        self.assertEqual(jump_switch.rejection_code, FsmRejectionCode.ILLEGAL_STAGE_TRANSITION)

        dep = self.fsm.preview_frame(
            "tk-1",
            _frame(4, {"step_id": "S4", "stage": "DEPRESSURIZE", "tool": "open_bypass"}),
        )
        self.fsm.commit_transition(dep)

        # Backward jump DEPRESSURIZE -> PREPARE blocked
        back = self.fsm.preview_frame(
            "tk-1",
            _frame(5, {"step_id": "S5", "stage": "PREPARE", "tool": "inspect_pressure"}),
        )
        self.assertEqual(back.rejection_code, FsmRejectionCode.ILLEGAL_STAGE_TRANSITION)

    def test_stage_tool_mismatch_and_unknown_tool_rejected(self) -> None:
        prep_ok = self.fsm.preview_frame(
            "tk-1",
            _frame(1, {"step_id": "S1", "stage": "PREPARE", "tool": "inspect_pressure"}),
        )
        self.fsm.commit_transition(prep_ok)

        wrong_stage = self.fsm.preview_frame(
            "tk-1",
            _frame(2, {"step_id": "S2", "stage": "PREPARE", "tool": "open_main_valve"}),
        )
        self.assertEqual(wrong_stage.rejection_code, FsmRejectionCode.STAGE_TOOL_MISMATCH)

        unknown = self.fsm.preview_frame(
            "tk-1",
            _frame(3, {"step_id": "S3", "stage": "PREPARE", "tool": "override_scada"}),
        )
        self.assertEqual(unknown.rejection_code, FsmRejectionCode.UNKNOWN_TOOL)

    def test_repeated_tool_loop_blocked_without_corrupting_state(self) -> None:
        for i in range(2):
            res = self.fsm.preview_frame(
                "tk-1",
                _frame(i + 1, {"step_id": f"S{i}", "stage": "PREPARE", "tool": "inspect_pressure", "valve_id": "MV-IN-101"}),
            )
            self.assertTrue(res.accepted)
            self.fsm.commit_transition(res)

        loop_hit = self.fsm.preview_frame(
            "tk-1",
            _frame(3, {"step_id": "S3", "stage": "PREPARE", "tool": "inspect_pressure", "valve_id": "MV-IN-101"}),
        )
        self.assertFalse(loop_hit.accepted)
        self.assertEqual(loop_hit.rejection_code, FsmRejectionCode.REPEATED_TOOL_LOOP)

        # Different tool advances cleanly
        advance = self.fsm.preview_frame(
            "tk-1",
            _frame(4, {"step_id": "S4", "stage": "DEPRESSURIZE", "tool": "open_bypass", "valve_id": "BV-101"}),
        )
        self.assertTrue(advance.accepted)

    def test_stale_matrix_version_blocks_transitions(self) -> None:
        self.fsm.mark_session_stale("tk-1")
        res = self.fsm.preview_frame(
            "tk-1",
            _frame(1, {"step_id": "S1", "stage": "PREPARE", "tool": "inspect_pressure"}),
            active_matrix_version="IMX-2026.02",
        )
        self.assertFalse(res.accepted)
        self.assertEqual(res.rejection_code, FsmRejectionCode.MATRIX_VERSION_STALE)

    def test_eof_check_flags_unclosed_actuation_stage(self) -> None:
        p = self.fsm.preview_frame("tk-1", _frame(1, {"step_id": "S1", "stage": "PREPARE", "tool": "inspect_pressure"}))
        self.fsm.commit_transition(p)
        d = self.fsm.preview_frame("tk-1", _frame(2, {"step_id": "S2", "stage": "DEPRESSURIZE", "tool": "open_bypass"}))
        self.fsm.commit_transition(d)
        eof = self.fsm.check_eof_state("tk-1")
        self.assertFalse(eof.accepted)
        self.assertEqual(eof.rejection_code, FsmRejectionCode.UNCLOSED_STAGE_AT_EOF)


if __name__ == "__main__":
    unittest.main()
