from __future__ import annotations

from .contracts import (
    LineStitchIssue,
    StitchConfig,
    StitchedLine,
    StitchIssueCode,
    StitchOutcome,
)

UTF8_BOM = b"\xef\xbb\xbf"


class Utf8LineStitcher:
    """Chunk-boundary-invariant UTF-8 line stitcher with BOM handling and offset tracking."""

    def __init__(self, config: StitchConfig | None = None) -> None:
        self._config = config or StitchConfig()
        self._config.validate()
        self._bom_probe = bytearray()
        self._bom_resolved = not self._config.strip_leading_bom
        self._bom_detected = False

        self._line_buf = bytearray()
        self._line_byte_start: int | None = None
        self._discarding_oversized = False
        self._oversized_start = 0

        self._total_bytes_seen = 0
        self._logical_byte_cursor = 0
        self._char_cursor = 0
        self._line_no = 1
        self._utf8_expected_cont = 0
        self._utf8_codepoint_len = 0
        self._utf8_first_byte = 0
        self._line_has_utf8_error = False

    @property
    def pending_bytes(self) -> int:
        return len(self._bom_probe) + len(self._line_buf)

    @property
    def bom_detected(self) -> bool:
        return self._bom_detected

    @property
    def total_bytes_seen(self) -> int:
        return self._total_bytes_seen

    def _reset_utf8_automaton(self) -> None:
        self._utf8_expected_cont = 0
        self._utf8_codepoint_len = 0
        self._utf8_first_byte = 0
        self._line_has_utf8_error = False

    def _step_utf8_byte(self, b: int) -> None:
        if self._utf8_expected_cont > 0:
            if 0x80 <= b <= 0xBF:
                if self._utf8_expected_cont == self._utf8_codepoint_len - 1:
                    if self._utf8_first_byte == 0xE0 and b < 0xA0:
                        self._line_has_utf8_error = True
                    elif self._utf8_first_byte == 0xED and b >= 0xA0:
                        self._line_has_utf8_error = True
                    elif self._utf8_first_byte == 0xF0 and b < 0x90:
                        self._line_has_utf8_error = True
                    elif self._utf8_first_byte == 0xF4 and b > 0x8F:
                        self._line_has_utf8_error = True
                self._utf8_expected_cont -= 1
                return
            self._line_has_utf8_error = True
            self._utf8_expected_cont = 0
        if b < 0x80:
            return
        if 0xC2 <= b <= 0xDF:
            self._utf8_first_byte = b
            self._utf8_codepoint_len = 2
            self._utf8_expected_cont = 1
        elif 0xE0 <= b <= 0xEF:
            self._utf8_first_byte = b
            self._utf8_codepoint_len = 3
            self._utf8_expected_cont = 2
        elif 0xF0 <= b <= 0xF4:
            self._utf8_first_byte = b
            self._utf8_codepoint_len = 4
            self._utf8_expected_cont = 3
        else:
            self._line_has_utf8_error = True

    def _decode_raw_line(
        self,
        raw: bytes,
        byte_start: int,
        byte_end: int,
        terminated: bool,
        issues: list[LineStitchIssue],
    ) -> StitchedLine | None:
        had_mid_codepoint = self._utf8_expected_cont > 0
        utf8_flagged = self._line_has_utf8_error or had_mid_codepoint
        self._reset_utf8_automaton()

        payload = raw[:-1] if raw.endswith(b"\r") else raw
        if not utf8_flagged:
            try:
                text = payload.decode("utf-8", errors="strict")
                char_start = self._char_cursor
                char_end = char_start + len(text)
                self._char_cursor = char_end + (1 if terminated else 0)
                line = StitchedLine(
                    line_no=self._line_no,
                    text=text,
                    byte_start=byte_start,
                    byte_end=byte_end,
                    char_start=char_start,
                    char_end=char_end,
                    encoding_used="utf-8",
                    terminated_by_newline=terminated,
                    bom_stripped=self._bom_detected and self._line_no == 1,
                )
                self._line_no += 1
                return line
            except UnicodeDecodeError:
                pass

        if not terminated and had_mid_codepoint:
            issues.append(
                LineStitchIssue(
                    code=StitchIssueCode.INCOMPLETE_UTF8_EOF,
                    line_no=self._line_no,
                    byte_offset=byte_start,
                    detail="stream ended in the middle of a multi-byte UTF-8 character",
                    raw_hex=payload[-16:].hex(),
                )
            )
            self._line_no += 1
            return None

        if self._config.allow_gb18030_fallback and payload:
            try:
                fallback_text = payload.decode("gb18030", errors="strict")
                if any("\u4e00" <= ch <= "\u9fff" for ch in fallback_text):
                    issues.append(
                        LineStitchIssue(
                            code=StitchIssueCode.GB18030_FALLBACK_USED,
                            line_no=self._line_no,
                            byte_offset=byte_start,
                            detail="non-UTF-8 line recovered via gb18030 fallback",
                            raw_hex=payload[:24].hex(),
                        )
                    )
                    char_start = self._char_cursor
                    char_end = char_start + len(fallback_text)
                    self._char_cursor = char_end + (1 if terminated else 0)
                    line = StitchedLine(
                        line_no=self._line_no,
                        text=fallback_text,
                        byte_start=byte_start,
                        byte_end=byte_end,
                        char_start=char_start,
                        char_end=char_end,
                        encoding_used="gb18030",
                        terminated_by_newline=terminated,
                        bom_stripped=self._bom_detected and self._line_no == 1,
                    )
                    self._line_no += 1
                    return line
            except UnicodeDecodeError:
                pass

        issues.append(
            LineStitchIssue(
                code=StitchIssueCode.INVALID_UTF8_SEQUENCE,
                line_no=self._line_no,
                byte_offset=byte_start,
                detail="invalid UTF-8 byte sequence could not be decoded",
                raw_hex=payload[:32].hex(),
            )
        )
        self._line_no += 1
        return None

    def _consume_logical_byte(
        self,
        b: int,
        lines: list[StitchedLine],
        issues: list[LineStitchIssue],
    ) -> None:
        pos = self._logical_byte_cursor
        self._logical_byte_cursor += 1

        if self._discarding_oversized:
            if b == 0x0A:
                self._discarding_oversized = False
                self._line_no += 1
                self._reset_utf8_automaton()
            return

        if b == 0x0A:
            start = self._line_byte_start if self._line_byte_start is not None else pos
            raw = bytes(self._line_buf)
            self._line_buf.clear()
            self._line_byte_start = None
            stitched = self._decode_raw_line(
                raw=raw,
                byte_start=start,
                byte_end=pos,
                terminated=True,
                issues=issues,
            )
            if stitched is not None:
                lines.append(stitched)
            return

        if self._line_byte_start is None:
            self._line_byte_start = pos

        if len(self._line_buf) >= self._config.max_line_bytes:
            self._oversized_start = self._line_byte_start
            excerpt = bytes(self._line_buf[:24]).hex()
            self._line_buf.clear()
            self._line_byte_start = None
            self._discarding_oversized = True
            self._reset_utf8_automaton()
            issues.append(
                LineStitchIssue(
                    code=StitchIssueCode.LINE_TOO_LONG,
                    line_no=self._line_no,
                    byte_offset=self._oversized_start,
                    detail=f"line exceeded max_line_bytes={self._config.max_line_bytes}",
                    raw_hex=excerpt,
                )
            )
            return

        self._line_buf.append(b)
        self._step_utf8_byte(b)

    def feed(self, chunk: bytes | bytearray | memoryview) -> StitchOutcome:
        if not chunk:
            return StitchOutcome(pending_bytes=self.pending_bytes, bom_detected=self._bom_detected)
        data = bytes(chunk)
        self._total_bytes_seen += len(data)
        lines: list[StitchedLine] = []
        issues: list[LineStitchIssue] = []

        idx = 0
        n = len(data)
        while not self._bom_resolved and idx < n:
            b = data[idx]
            idx += 1
            self._bom_probe.append(b)
            probe_len = len(self._bom_probe)
            if self._bom_probe != UTF8_BOM[:probe_len]:
                self._bom_resolved = True
                pending = bytes(self._bom_probe)
                self._bom_probe.clear()
                for pb in pending:
                    self._consume_logical_byte(pb, lines, issues)
            elif probe_len == len(UTF8_BOM):
                self._bom_resolved = True
                self._bom_detected = True
                self._bom_probe.clear()

        for b in data[idx:]:
            self._consume_logical_byte(b, lines, issues)

        return StitchOutcome(
            lines=tuple(lines),
            issues=tuple(issues),
            pending_bytes=self.pending_bytes,
            bom_detected=self._bom_detected,
        )

    def flush_eof(self) -> StitchOutcome:
        lines: list[StitchedLine] = []
        issues: list[LineStitchIssue] = []

        if not self._bom_resolved and self._bom_probe:
            self._bom_resolved = True
            pending = bytes(self._bom_probe)
            self._bom_probe.clear()
            for pb in pending:
                self._consume_logical_byte(pb, lines, issues)

        if self._discarding_oversized:
            self._discarding_oversized = False
            self._reset_utf8_automaton()
            return StitchOutcome(
                lines=tuple(lines),
                issues=tuple(issues),
                pending_bytes=0,
                bom_detected=self._bom_detected,
            )

        if self._line_buf:
            start = self._line_byte_start if self._line_byte_start is not None else self._logical_byte_cursor
            raw = bytes(self._line_buf)
            self._line_buf.clear()
            self._line_byte_start = None
            stitched = self._decode_raw_line(
                raw=raw,
                byte_start=start,
                byte_end=self._logical_byte_cursor,
                terminated=False,
                issues=issues,
            )
            if stitched is not None:
                lines.append(stitched)

        return StitchOutcome(
            lines=tuple(lines),
            issues=tuple(issues),
            pending_bytes=0,
            bom_detected=self._bom_detected,
        )
