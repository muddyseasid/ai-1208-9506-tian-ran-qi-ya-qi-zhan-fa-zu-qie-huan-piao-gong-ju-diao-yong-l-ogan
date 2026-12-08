from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from .contracts import LexerConfig, LexFaultCode, LexFaultEvent, ParsedJsonFrame

STRICT_JSON_NUM_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$")
SIMPLE_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
NUM_CHARS = frozenset("0123456789.eE+-")
WHITESPACE = frozenset(" \t\r")


@dataclass
class _ContainerFrame:
    kind: str
    container: Any
    expect: str
    start_pos: int
    pending_key: str | None = None
    key_count: int = 0


class _LexAbort(Exception):
    def __init__(self, code: LexFaultCode, detail: str, char_offset: int) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.char_offset = char_offset


class NdjsonCharLexer:
    """True incremental character-level JSON lexer and stack parser for NDJSON streams."""

    def __init__(self, config: LexerConfig | None = None) -> None:
        self._config = config or LexerConfig()
        self._config.validate()
        self._line_no = 1
        self._char_cursor = 0
        self._line_byte_start = 0
        self._line_byte_end = 0
        self._reset_line_state()

    def _reset_line_state(self) -> None:
        self._mode = "IDLE"
        self._stack: list[_ContainerFrame] = []
        self._root_set = False
        self._root_value: Any = None
        self._frame_char_start: int | None = None
        self._frame_char_end: int = self._char_cursor
        self._max_depth_seen = 0
        self._field_spans: dict[str, tuple[int, int]] = {}
        self._str_buf: list[str] = []
        self._str_inner_start = 0
        self._hex_buf: list[str] = []
        self._high_surrogate: int | None = None
        self._tok_buf: list[str] = []
        self._tok_start = 0
        self._line_failed = False
        self._line_excerpt: list[str] = []

    def _push_value(self, value: Any, span: tuple[int, int]) -> None:
        if not self._stack:
            if self._root_set:
                raise _LexAbort(
                    LexFaultCode.INVALID_JSON_SYNTAX,
                    "unexpected trailing token after JSON root value",
                    span[0],
                )
            self._root_value = value
            self._root_set = True
            self._frame_char_end = span[1]
            return

        top = self._stack[-1]
        if top.kind == "array":
            if top.expect not in ("value_or_end", "value"):
                raise _LexAbort(
                    LexFaultCode.INVALID_JSON_SYNTAX,
                    "expected ',' or ']' inside JSON array",
                    span[0],
                )
            top.container.append(value)
            top.expect = "comma_or_end"
            return

        if top.expect == "value":
            assert top.pending_key is not None
            top.container[top.pending_key] = value
            if len(self._stack) == 1:
                self._field_spans[top.pending_key] = span
            top.pending_key = None
            top.expect = "comma_or_end"
            return

        raise _LexAbort(
            LexFaultCode.INVALID_JSON_SYNTAX,
            "unexpected value inside JSON object",
            span[0],
        )

    def _on_string_complete(self, text: str, inner_start: int, inner_end: int) -> None:
        if self._stack and self._stack[-1].kind == "object" and self._stack[-1].expect in ("key_or_end", "key"):
            top = self._stack[-1]
            top.key_count += 1
            if top.key_count > self._config.max_keys_per_object:
                raise _LexAbort(
                    LexFaultCode.TOO_MANY_KEYS,
                    f"object exceeded max_keys_per_object={self._config.max_keys_per_object}",
                    inner_start,
                )
            top.pending_key = text
            top.expect = "colon"
            return
        self._push_value(text, (inner_start, inner_end))

    def _finalize_number(self, end_pos: int) -> None:
        raw = "".join(self._tok_buf)
        start = self._tok_start
        self._tok_buf.clear()
        self._mode = "IDLE"
        if not STRICT_JSON_NUM_RE.match(raw):
            raise _LexAbort(LexFaultCode.INVALID_NUMBER, f"malformed JSON number {raw!r}", start)
        if "." in raw or "e" in raw or "E" in raw:
            val: int | float = float(raw)
            if not math.isfinite(val):
                raise _LexAbort(LexFaultCode.INVALID_NUMBER, f"non-finite number {raw!r}", start)
        else:
            val = int(raw)
        self._push_value(val, (start, end_pos))

    def _finalize_literal(self, end_pos: int) -> None:
        raw = "".join(self._tok_buf)
        start = self._tok_start
        self._tok_buf.clear()
        self._mode = "IDLE"
        if raw == "true":
            self._push_value(True, (start, end_pos))
        elif raw == "false":
            self._push_value(False, (start, end_pos))
        elif raw == "null":
            self._push_value(None, (start, end_pos))
        else:
            raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, f"unknown JSON literal {raw!r}", start)

    def _step_string_mode(self, ch: str, pos: int) -> None:
        if self._mode == "STRING":
            if ch == '"':
                text = "".join(self._str_buf)
                self._str_buf.clear()
                self._mode = "IDLE"
                self._on_string_complete(text, self._str_inner_start, pos)
                return
            if ch == "\\":
                self._mode = "STRING_ESCAPE"
                return
            if ord(ch) < 0x20:
                raise _LexAbort(LexFaultCode.INVALID_ESCAPE, "unescaped control character in JSON string", pos)
            if len(self._str_buf) >= self._config.max_string_chars:
                raise _LexAbort(
                    LexFaultCode.STRING_TOO_LONG,
                    f"JSON string exceeded max_string_chars={self._config.max_string_chars}",
                    pos,
                )
            self._str_buf.append(ch)
            return

        if self._mode == "STRING_ESCAPE":
            if ch in SIMPLE_ESCAPES:
                self._str_buf.append(SIMPLE_ESCAPES[ch])
                self._mode = "STRING"
                return
            if ch == "u":
                self._hex_buf.clear()
                self._mode = "STRING_UNICODE"
                return
            raise _LexAbort(LexFaultCode.INVALID_ESCAPE, f"invalid escape sequence \\{ch}", pos)

        if self._mode == "STRING_UNICODE":
            if ch not in HEX_DIGITS:
                raise _LexAbort(LexFaultCode.INVALID_ESCAPE, "invalid hex digit in \\uXXXX escape", pos)
            self._hex_buf.append(ch)
            if len(self._hex_buf) == 4:
                codepoint = int("".join(self._hex_buf), 16)
                self._hex_buf.clear()
                if 0xD800 <= codepoint <= 0xDBFF:
                    self._high_surrogate = codepoint
                    self._mode = "STRING_SURROGATE_BS"
                elif 0xDC00 <= codepoint <= 0xDFFF:
                    raise _LexAbort(LexFaultCode.INVALID_ESCAPE, "unpaired low UTF-16 surrogate", pos)
                else:
                    self._str_buf.append(chr(codepoint))
                    self._mode = "STRING"
            return

        if self._mode == "STRING_SURROGATE_BS":
            if ch != "\\":
                raise _LexAbort(LexFaultCode.INVALID_ESCAPE, "expected low surrogate after high surrogate", pos)
            self._mode = "STRING_SURROGATE_U"
            return

        if self._mode == "STRING_SURROGATE_U":
            if ch != "u":
                raise _LexAbort(LexFaultCode.INVALID_ESCAPE, "expected \\u low surrogate escape", pos)
            self._hex_buf.clear()
            self._mode = "STRING_SURROGATE_HEX"
            return

        if self._mode == "STRING_SURROGATE_HEX":
            if ch not in HEX_DIGITS:
                raise _LexAbort(LexFaultCode.INVALID_ESCAPE, "invalid hex digit in low surrogate", pos)
            self._hex_buf.append(ch)
            if len(self._hex_buf) == 4:
                low = int("".join(self._hex_buf), 16)
                self._hex_buf.clear()
                if not (0xDC00 <= low <= 0xDFFF):
                    raise _LexAbort(LexFaultCode.INVALID_ESCAPE, "invalid low surrogate code unit", pos)
                assert self._high_surrogate is not None
                combined = 0x10000 + ((self._high_surrogate - 0xD800) << 10) + (low - 0xDC00)
                self._high_surrogate = None
                self._str_buf.append(chr(combined))
                self._mode = "STRING"

    def _step_idle_char(self, ch: str, pos: int) -> None:
        if ch in WHITESPACE:
            return
        if self._frame_char_start is None:
            self._frame_char_start = pos

        if ch == "{":
            if self._stack and self._stack[-1].kind == "object" and self._stack[-1].expect != "value":
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "unexpected '{' inside object", pos)
            if self._stack and self._stack[-1].kind == "array" and self._stack[-1].expect not in ("value_or_end", "value"):
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "unexpected '{' inside array", pos)
            if not self._stack and self._root_set:
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "trailing '{' after root value", pos)
            if len(self._stack) + 1 > self._config.max_nesting_depth:
                raise _LexAbort(
                    LexFaultCode.EXCESSIVE_NESTING,
                    f"JSON nesting exceeded max_nesting_depth={self._config.max_nesting_depth}",
                    pos,
                )
            self._stack.append(_ContainerFrame(kind="object", container={}, expect="key_or_end", start_pos=pos))
            self._max_depth_seen = max(self._max_depth_seen, len(self._stack))
            return

        if ch == "[":
            if self._stack and self._stack[-1].kind == "object" and self._stack[-1].expect != "value":
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "unexpected '[' inside object", pos)
            if self._stack and self._stack[-1].kind == "array" and self._stack[-1].expect not in ("value_or_end", "value"):
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "unexpected '[' inside array", pos)
            if not self._stack and self._root_set:
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "trailing '[' after root value", pos)
            if len(self._stack) + 1 > self._config.max_nesting_depth:
                raise _LexAbort(
                    LexFaultCode.EXCESSIVE_NESTING,
                    f"JSON nesting exceeded max_nesting_depth={self._config.max_nesting_depth}",
                    pos,
                )
            self._stack.append(_ContainerFrame(kind="array", container=[], expect="value_or_end", start_pos=pos))
            self._max_depth_seen = max(self._max_depth_seen, len(self._stack))
            return

        if ch == "}":
            if not self._stack or self._stack[-1].kind != "object":
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "unexpected '}'", pos)
            top = self._stack[-1]
            if top.expect not in ("key_or_end", "comma_or_end"):
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "premature '}' before object entry finished", pos)
            closed = self._stack.pop()
            self._push_value(closed.container, (closed.start_pos, pos + 1))
            return

        if ch == "]":
            if not self._stack or self._stack[-1].kind != "array":
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "unexpected ']'", pos)
            top = self._stack[-1]
            if top.expect not in ("value_or_end", "comma_or_end"):
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "premature ']' after trailing comma", pos)
            closed = self._stack.pop()
            self._push_value(closed.container, (closed.start_pos, pos + 1))
            return

        if ch == ":":
            if not self._stack or self._stack[-1].kind != "object" or self._stack[-1].expect != "colon":
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "unexpected ':'", pos)
            self._stack[-1].expect = "value"
            return

        if ch == ",":
            if not self._stack or self._stack[-1].expect != "comma_or_end":
                raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, "unexpected ','", pos)
            self._stack[-1].expect = "key" if self._stack[-1].kind == "object" else "value"
            return

        if ch == '"':
            self._str_buf.clear()
            self._str_inner_start = pos + 1
            self._mode = "STRING"
            return

        if ch == "-" or ("0" <= ch <= "9"):
            self._tok_buf = [ch]
            self._tok_start = pos
            self._mode = "NUMBER"
            return

        if ch in ("t", "f", "n"):
            self._tok_buf = [ch]
            self._tok_start = pos
            self._mode = "LITERAL"
            return

        raise _LexAbort(LexFaultCode.INVALID_JSON_SYNTAX, f"unexpected character {ch!r}", pos)

    def _step_char(self, ch: str, pos: int) -> None:
        if len(self._line_excerpt) < 160:
            self._line_excerpt.append(ch)
        if self._mode.startswith("STRING"):
            self._step_string_mode(ch, pos)
            return
        if self._mode == "NUMBER":
            if ch in NUM_CHARS:
                self._tok_buf.append(ch)
                return
            self._finalize_number(pos)
            self._step_idle_char(ch, pos)
            return
        if self._mode == "LITERAL":
            if "a" <= ch <= "z":
                self._tok_buf.append(ch)
                return
            self._finalize_literal(pos)
            self._step_idle_char(ch, pos)
            return
        self._step_idle_char(ch, pos)

    def _close_current_line(self, is_eof: bool) -> tuple[ParsedJsonFrame | None, LexFaultEvent | None]:
        line_no = self._line_no
        excerpt = "".join(self._line_excerpt)
        byte_start = self._line_byte_start
        byte_end = self._line_byte_end
        if self._line_failed:
            self._line_no += 1
            self._reset_line_state()
            return None, None

        try:
            if self._mode == "NUMBER":
                self._finalize_number(self._char_cursor)
            elif self._mode == "LITERAL":
                self._finalize_literal(self._char_cursor)
            elif self._mode.startswith("STRING"):
                code = LexFaultCode.TRUNCATED_EOF_FRAME if is_eof else LexFaultCode.UNCLOSED_STRING
                raise _LexAbort(code, "unterminated JSON string at line boundary", self._char_cursor)

            if not self._root_set and not self._stack:
                self._line_no += 1
                self._reset_line_state()
                return None, None

            if self._stack:
                code = LexFaultCode.TRUNCATED_EOF_FRAME if is_eof else LexFaultCode.UNCLOSED_JSON_FRAME
                raise _LexAbort(code, "unclosed JSON container at line boundary", self._char_cursor)

            if not isinstance(self._root_value, dict):
                raise _LexAbort(
                    LexFaultCode.NON_OBJECT_FRAME,
                    f"expected JSON object frame, got {type(self._root_value).__name__}",
                    self._frame_char_start or self._char_cursor,
                )

            frame = ParsedJsonFrame(
                line_no=line_no,
                payload=self._root_value,
                char_start=self._frame_char_start if self._frame_char_start is not None else self._char_cursor,
                char_end=self._frame_char_end,
                byte_start=byte_start,
                byte_end=byte_end,
                field_spans=dict(self._field_spans),
                max_depth_seen=self._max_depth_seen,
            )
            self._line_no += 1
            self._reset_line_state()
            return frame, None
        except _LexAbort as err:
            fault = LexFaultEvent(
                code=err.code,
                line_no=line_no,
                char_offset=err.char_offset,
                byte_offset=byte_start,
                detail=err.detail,
                raw_excerpt=excerpt,
            )
            self._line_no += 1
            self._reset_line_state()
            return None, fault

    def feed_chars(
        self,
        text: str,
        byte_start: int | None = None,
        byte_end: int | None = None,
    ) -> tuple[list[ParsedJsonFrame], list[LexFaultEvent]]:
        frames: list[ParsedJsonFrame] = []
        faults: list[LexFaultEvent] = []
        if byte_start is not None:
            self._line_byte_start = byte_start
        if byte_end is not None:
            self._line_byte_end = byte_end
        for ch in text:
            if ch == "\n":
                frame, fault = self._close_current_line(is_eof=False)
                self._char_cursor += 1
                if frame is not None:
                    frames.append(frame)
                if fault is not None:
                    faults.append(fault)
                continue
            pos = self._char_cursor
            self._char_cursor += 1
            if self._line_failed:
                continue
            try:
                self._step_char(ch, pos)
            except _LexAbort as err:
                self._line_failed = True
                faults.append(
                    LexFaultEvent(
                        code=err.code,
                        line_no=self._line_no,
                        char_offset=err.char_offset,
                        byte_offset=self._line_byte_start,
                        detail=err.detail,
                        raw_excerpt="".join(self._line_excerpt),
                    )
                )
        return frames, faults

    def finish_eof(self) -> tuple[list[ParsedJsonFrame], list[LexFaultEvent]]:
        frame, fault = self._close_current_line(is_eof=True)
        return ([frame] if frame is not None else []), ([fault] if fault is not None else [])

    def parse_stitched_line(
        self,
        line_text: str,
        line_no: int,
        char_start: int,
        byte_start: int,
        byte_end: int,
        terminated: bool,
    ) -> tuple[ParsedJsonFrame | None, LexFaultEvent | None]:
        self._line_no = line_no
        self._char_cursor = char_start
        self._line_byte_start = byte_start
        self._line_byte_end = byte_end
        self._reset_line_state()

        faults: list[LexFaultEvent] = []
        for ch in line_text:
            pos = self._char_cursor
            self._char_cursor += 1
            if self._line_failed:
                continue
            try:
                self._step_char(ch, pos)
            except _LexAbort as err:
                self._line_failed = True
                faults.append(
                    LexFaultEvent(
                        code=err.code,
                        line_no=line_no,
                        char_offset=err.char_offset,
                        byte_offset=byte_start,
                        detail=err.detail,
                        raw_excerpt="".join(self._line_excerpt),
                    )
                )
        frame, close_fault = self._close_current_line(is_eof=not terminated)
        if faults:
            return None, faults[0]
        return frame, close_fault
