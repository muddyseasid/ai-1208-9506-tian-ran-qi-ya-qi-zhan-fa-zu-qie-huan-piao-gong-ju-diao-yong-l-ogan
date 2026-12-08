from __future__ import annotations

import unittest

from gas_valve_ticket.ndjson_char_lexer.contracts import LexerConfig, LexFaultCode
from gas_valve_ticket.ndjson_char_lexer.service import NdjsonCharLexer


class TestNdjsonCharLexer(unittest.TestCase):
    def test_single_char_feed_matches_whole_line_with_escapes_and_surrogates(self) -> None:
        # Includes escaped quotes, backslash, Chinese text, UTF-16 surrogate pair for 🔧 (\uD83D\uDD27), floats, sci-notation
        line = (
            '{"step_id":"S01","station_name":"中卫\\"1号\\"站\\uD83D\\uDD27",'
            '"upstream_mpa":6.82,"delta":-1.5e-1,"nested":{"tags":["主阀","旁通"],'
            '"ok":true,"note":null}}\n'
        )
        lex_char = NdjsonCharLexer()
        frames_char, faults_char = [], []
        for ch in line:
            fr, fl = lex_char.feed_chars(ch)
            frames_char.extend(fr)
            faults_char.extend(fl)

        lex_full = NdjsonCharLexer()
        frames_full, faults_full = lex_full.feed_chars(line)

        self.assertEqual(faults_char, [])
        self.assertEqual(faults_full, [])
        self.assertEqual(len(frames_char), 1)
        self.assertEqual(frames_char[0].payload, frames_full[0].payload)
        self.assertEqual(frames_char[0].field_spans, frames_full[0].field_spans)
        self.assertEqual(frames_char[0].payload["station_name"], '中卫"1号"站🔧')
        self.assertAlmostEqual(frames_char[0].payload["delta"], -0.15)
        self.assertIsNone(frames_char[0].payload["nested"]["note"])

    def test_field_char_spans_slice_original_multibyte_text_accurately(self) -> None:
        line = '{"station_name":"中卫压气站①号区P\u0301🔥","valve_id":"MV-IN-101","upstream_mpa":6.45}'
        lexer = NdjsonCharLexer()
        frame, fault = lexer.parse_stitched_line(
            line_text=line,
            line_no=1,
            char_start=100,
            byte_start=200,
            byte_end=200 + len(line.encode("utf-8")),
            terminated=True,
        )
        self.assertIsNone(fault)
        assert frame is not None
        s_start, s_end = frame.field_spans["station_name"]
        v_start, v_end = frame.field_spans["valve_id"]
        self.assertEqual(line[s_start - 100 : s_end - 100], "中卫压气站①号区P\u0301🔥")
        self.assertEqual(line[v_start - 100 : v_end - 100], "MV-IN-101")

    def test_excessive_nesting_depth_rejected_and_next_line_resyncs(self) -> None:
        lexer = NdjsonCharLexer(LexerConfig(max_nesting_depth=4))
        deep = '{"a":[[[[{"x":1}]]]]}\n'
        valid = '{"step_id":"S02","ok":true}\n'
        frames, faults = lexer.feed_chars(deep + valid)
        self.assertEqual(len(faults), 1)
        self.assertEqual(faults[0].code, LexFaultCode.EXCESSIVE_NESTING)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].payload["step_id"], "S02")
        self.assertEqual(frames[0].line_no, 2)

    def test_truncated_eof_frame_and_unclosed_string_detected(self) -> None:
        lexer = NdjsonCharLexer()
        frames1, faults1 = lexer.feed_chars('{"step_id":"S01","stage":"PREPARE"}\n{"step_id":"S02","stage":"SWIT')
        frames2, faults2 = lexer.finish_eof()
        self.assertEqual(len(frames1), 1)
        self.assertEqual(len(faults1), 0)
        self.assertEqual(len(frames2), 0)
        self.assertEqual(len(faults2), 1)
        self.assertEqual(faults2[0].code, LexFaultCode.TRUNCATED_EOF_FRAME)
        self.assertEqual(faults2[0].line_no, 2)

    def test_malformed_numbers_and_unpaired_surrogates_rejected(self) -> None:
        lexer = NdjsonCharLexer()
        _, f_num = lexer.parse_stitched_line('{"p":01}', 1, 0, 0, 8, True)
        _, f_sur = lexer.parse_stitched_line('{"s":"\\uDC00"}', 2, 9, 9, 23, True)
        _, f_arr = lexer.parse_stitched_line('[1,2,3]', 3, 24, 24, 31, True)
        assert f_num is not None and f_sur is not None and f_arr is not None
        self.assertEqual(f_num.code, LexFaultCode.INVALID_NUMBER)
        self.assertEqual(f_sur.code, LexFaultCode.INVALID_ESCAPE)
        self.assertEqual(f_arr.code, LexFaultCode.NON_OBJECT_FRAME)

    def test_too_many_keys_and_string_length_bounds(self) -> None:
        lexer = NdjsonCharLexer(LexerConfig(max_keys_per_object=2, max_string_chars=16))
        _, f_keys = lexer.parse_stitched_line('{"a":1,"b":2,"c":3}', 1, 0, 0, 19, True)
        _, f_str = lexer.parse_stitched_line('{"a":"0123456789abcdefX"}', 2, 20, 20, 45, True)
        assert f_keys is not None and f_str is not None
        self.assertEqual(f_keys.code, LexFaultCode.TOO_MANY_KEYS)
        self.assertEqual(f_str.code, LexFaultCode.STRING_TOO_LONG)


if __name__ == "__main__":
    unittest.main()
