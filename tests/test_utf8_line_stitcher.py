from __future__ import annotations

import random
import unittest

from gas_valve_ticket.utf8_line_stitcher.contracts import StitchConfig, StitchIssueCode
from gas_valve_ticket.utf8_line_stitcher.service import Utf8LineStitcher


class TestUtf8LineStitcher(unittest.TestCase):
    def test_bom_stripped_when_split_single_byte(self) -> None:
        raw = b"\xef\xbb\xbf" + '{"station":"中卫压气站"}\n{"station":"榆林站"}\n'.encode("utf-8")
        stitcher = Utf8LineStitcher()
        lines = []
        for idx in range(len(raw)):
            out = stitcher.feed(raw[idx : idx + 1])
            lines.extend(out.lines)
        eof = stitcher.flush_eof()
        lines.extend(eof.lines)

        self.assertTrue(stitcher.bom_detected)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].text, '{"station":"中卫压气站"}')
        self.assertTrue(lines[0].bom_stripped)
        self.assertEqual(lines[0].byte_start, 0)
        self.assertEqual(lines[0].char_start, 0)
        self.assertEqual(lines[1].char_start, len(lines[0].text) + 1)

    def test_fullwidth_cjk_starting_with_0xef_not_confused_with_bom(self) -> None:
        # Fullwidth exclamation mark '！' encodes as \xef\xbc\x81 (shares 0xef lead byte with BOM)
        text = "！中卫压气站通知\n"
        raw = text.encode("utf-8")
        stitcher = Utf8LineStitcher()
        lines = []
        for i in range(len(raw)):
            lines.extend(stitcher.feed(raw[i : i + 1]).lines)
        self.assertFalse(stitcher.bom_detected)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].text, "！中卫压气站通知")

    def test_multibyte_cjk_emoji_and_combining_char_chunk_invariance(self) -> None:
        payload = (
            b"\xef\xbb\xbf"
            + '{"station":"霍尔果斯压气站P\u0301🔥","valve":"MV-IN-101"}\r\n'.encode("utf-8")
            + '{"remark":"旁通均压完成✅，准备开主阀🔧"}\n'.encode("utf-8")
        )

        def run_with_sizes(sizes: list[int]) -> list[tuple]:
            st = Utf8LineStitcher()
            collected = []
            pos = 0
            idx = 0
            while pos < len(payload):
                step = sizes[idx % len(sizes)]
                idx += 1
                collected.extend(st.feed(payload[pos : pos + step]).lines)
                pos += step
            collected.extend(st.flush_eof().lines)
            return [
                (ln.line_no, ln.text, ln.byte_start, ln.byte_end, ln.char_start, ln.char_end, ln.bom_stripped)
                for ln in collected
            ]

        single = run_with_sizes([1])
        rng = random.Random(101)
        random_chunks = run_with_sizes([rng.randint(1, 7) for _ in range(50)])
        whole = run_with_sizes([len(payload)])
        self.assertEqual(single, random_chunks)
        self.assertEqual(single, whole)
        self.assertIn("P\u0301🔥", single[0][1])

    def test_gb18030_fallback_and_invalid_utf8_recovery(self) -> None:
        gb_line = '{"remark":"旧终端站场压差正常"}\n'.encode("gb18030")
        bad_bytes = b"\xff\xfe\x80\x81\n"
        good_line = '{"remark":"后续UTF8恢复"}\n'.encode("utf-8")
        raw = gb_line + bad_bytes + good_line

        stitcher = Utf8LineStitcher(StitchConfig(allow_gb18030_fallback=True))
        lines, issues = [], []
        for i in range(0, len(raw), 3):
            out = stitcher.feed(raw[i : i + 3])
            lines.extend(out.lines)
            issues.extend(out.issues)

        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].encoding_used, "gb18030")
        self.assertIn("旧终端站场压差正常", lines[0].text)
        self.assertEqual(lines[1].encoding_used, "utf-8")
        self.assertEqual(lines[1].text, '{"remark":"后续UTF8恢复"}')
        issue_codes = [iss.code for iss in issues]
        self.assertIn(StitchIssueCode.GB18030_FALLBACK_USED, issue_codes)
        self.assertIn(StitchIssueCode.INVALID_UTF8_SEQUENCE, issue_codes)

    def test_incomplete_utf8_at_eof_emits_fault(self) -> None:
        # Cut inside 3-byte UTF-8 sequence for '中' (\xe4\xb8\xad)
        raw = '{"station":"中卫"}\n'.encode("utf-8") + b'{"station":"\xe4\xb8'
        stitcher = Utf8LineStitcher()
        out1 = stitcher.feed(raw)
        eof = stitcher.flush_eof()
        self.assertEqual(len(out1.lines), 1)
        self.assertEqual(len(eof.lines), 0)
        self.assertEqual(len(eof.issues), 1)
        self.assertEqual(eof.issues[0].code, StitchIssueCode.INCOMPLETE_UTF8_EOF)
        self.assertEqual(eof.issues[0].line_no, 2)

    def test_oversized_line_bounded_discard_and_resync(self) -> None:
        stitcher = Utf8LineStitcher(StitchConfig(max_line_bytes=64))
        huge = b"{" + (b"a" * 120) + b"}\n"
        tail = b'{"ok":true}\n'
        out = stitcher.feed(huge + tail)
        self.assertEqual(len(out.issues), 1)
        self.assertEqual(out.issues[0].code, StitchIssueCode.LINE_TOO_LONG)
        self.assertEqual(len(out.lines), 1)
        self.assertEqual(out.lines[0].text, '{"ok":true}')
        self.assertEqual(out.lines[0].line_no, 2)


if __name__ == "__main__":
    unittest.main()
