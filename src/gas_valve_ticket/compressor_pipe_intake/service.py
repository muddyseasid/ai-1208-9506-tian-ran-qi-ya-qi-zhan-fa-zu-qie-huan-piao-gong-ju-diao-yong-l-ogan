from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from ..station_ticket_ledger.contracts import SessionStatus
from ..station_ticket_ledger.service import StationTicketLedger
from ..utf8_line_stitcher.contracts import LineStitchIssue, StitchConfig, StitchedLine
from ..utf8_line_stitcher.service import Utf8LineStitcher
from .contracts import (
    IntakeBackpressureError,
    IntakeChunkBatch,
    IntakeConfig,
    IntakeSessionError,
    PipeStreamBinding,
)


@dataclass
class _PipeSessionSlot:
    session_id: str
    station_id: str
    pipe_segment: str
    matrix_version: str
    stitcher: Utf8LineStitcher
    staged_chunks: deque[bytes] = field(default_factory=deque)
    staged_bytes: int = 0
    accepted_bytes: int = 0
    lines_emitted: int = 0
    issues_seen: int = 0
    closed: bool = False


class CompressorPipeIntake:
    """Bounded multi-session byte intake gateway binding pipe streams to matrix versions."""

    def __init__(
        self,
        ledger: StationTicketLedger,
        config: IntakeConfig | None = None,
    ) -> None:
        self._ledger = ledger
        self._config = config or IntakeConfig()
        self._config.validate()
        self._sessions: dict[str, _PipeSessionSlot] = {}
        self._global_staged_bytes = 0

    @property
    def config(self) -> IntakeConfig:
        return self._config

    @property
    def global_pending_bytes(self) -> int:
        stitch_pending = sum(slot.stitcher.pending_bytes for slot in self._sessions.values() if not slot.closed)
        return self._global_staged_bytes + stitch_pending

    def open_stream(
        self,
        session_id: str,
        station_id: str,
        pipe_segment: str,
    ) -> PipeStreamBinding:
        if session_id in self._sessions:
            raise IntakeSessionError(f"stream session already open: {session_id}")
        active_count = sum(1 for slot in self._sessions.values() if not slot.closed)
        if active_count >= self._config.max_active_sessions:
            raise IntakeBackpressureError(
                f"active sessions reached limit {self._config.max_active_sessions}"
            )
        record = self._ledger.open_session(
            session_id=session_id,
            station_id=station_id,
            pipe_segment=pipe_segment,
        )
        stitcher = Utf8LineStitcher(
            StitchConfig(
                max_line_bytes=self._config.max_line_bytes,
                allow_gb18030_fallback=self._config.allow_gb18030_fallback,
                strip_leading_bom=self._config.strip_leading_bom,
            )
        )
        slot = _PipeSessionSlot(
            session_id=record.session_id,
            station_id=record.station_id,
            pipe_segment=record.pipe_segment,
            matrix_version=record.matrix_version,
            stitcher=stitcher,
        )
        self._sessions[session_id] = slot
        return self._snapshot_slot(slot)

    def _require_slot(self, session_id: str, allow_closed: bool = False) -> _PipeSessionSlot:
        slot = self._sessions.get(session_id)
        if slot is None:
            raise IntakeSessionError(f"unknown intake session: {session_id}")
        if slot.closed and not allow_closed:
            raise IntakeSessionError(f"intake session already closed: {session_id}")
        return slot

    def _snapshot_slot(self, slot: _PipeSessionSlot) -> PipeStreamBinding:
        return PipeStreamBinding(
            session_id=slot.session_id,
            station_id=slot.station_id,
            pipe_segment=slot.pipe_segment,
            matrix_version=slot.matrix_version,
            accepted_bytes=slot.accepted_bytes,
            staged_bytes=slot.staged_bytes,
            stitcher_pending_bytes=slot.stitcher.pending_bytes,
            lines_emitted=slot.lines_emitted,
            issues_seen=slot.issues_seen,
            closed=slot.closed,
        )

    def get_binding(self, session_id: str) -> PipeStreamBinding:
        slot = self._require_slot(session_id, allow_closed=True)
        return self._snapshot_slot(slot)

    def list_bindings(self) -> list[PipeStreamBinding]:
        return [self._snapshot_slot(self._sessions[sid]) for sid in sorted(self._sessions)]

    def stage_chunk(self, session_id: str, chunk: bytes | bytearray | memoryview) -> PipeStreamBinding:
        slot = self._require_slot(session_id)
        data = bytes(chunk)
        if not data:
            return self._snapshot_slot(slot)
        projected_session = slot.staged_bytes + slot.stitcher.pending_bytes + len(data)
        if projected_session > self._config.max_session_buffer_bytes:
            raise IntakeBackpressureError(
                f"session {session_id} pending bytes {projected_session} > limit {self._config.max_session_buffer_bytes}"
            )
        projected_global = self.global_pending_bytes + len(data)
        if projected_global > self._config.max_global_pending_bytes:
            raise IntakeBackpressureError(
                f"global pending bytes {projected_global} > limit {self._config.max_global_pending_bytes}"
            )
        slot.staged_chunks.append(data)
        slot.staged_bytes += len(data)
        self._global_staged_bytes += len(data)
        return self._snapshot_slot(slot)

    def drain_staged(self, session_id: str) -> IntakeChunkBatch:
        slot = self._require_slot(session_id)
        lines: list[StitchedLine] = []
        issues: list[LineStitchIssue] = []
        while slot.staged_chunks:
            chunk = slot.staged_chunks.popleft()
            slot.staged_bytes -= len(chunk)
            self._global_staged_bytes -= len(chunk)
            slot.accepted_bytes += len(chunk)
            outcome = slot.stitcher.feed(chunk)
            lines.extend(outcome.lines)
            issues.extend(outcome.issues)
        slot.lines_emitted += len(lines)
        slot.issues_seen += len(issues)
        return IntakeChunkBatch(
            session_id=slot.session_id,
            station_id=slot.station_id,
            matrix_version=slot.matrix_version,
            lines=tuple(lines),
            issues=tuple(issues),
            accepted_bytes=slot.accepted_bytes,
            pending_bytes=slot.staged_bytes + slot.stitcher.pending_bytes,
            bom_detected=slot.stitcher.bom_detected,
        )

    def ingest_chunk(self, session_id: str, chunk: bytes | bytearray | memoryview) -> IntakeChunkBatch:
        slot = self._require_slot(session_id)
        data = bytes(chunk)
        if not data:
            return self.drain_staged(session_id)

        all_lines: list[StitchedLine] = []
        all_issues: list[LineStitchIssue] = []
        if slot.staged_chunks:
            drained = self.drain_staged(session_id)
            all_lines.extend(drained.lines)
            all_issues.extend(drained.issues)

        window = self._config.max_session_buffer_bytes
        offset = 0
        total_len = len(data)
        while offset < total_len:
            avail = window - slot.stitcher.pending_bytes
            if avail <= 0:
                raise IntakeBackpressureError(
                    f"session {session_id} stitcher backlog reached {self._config.max_session_buffer_bytes} bytes"
                )
            piece = data[offset : offset + avail]
            if self.global_pending_bytes + len(piece) > self._config.max_global_pending_bytes:
                raise IntakeBackpressureError(
                    f"global pending byte budget {self._config.max_global_pending_bytes} exceeded"
                )
            offset += len(piece)
            slot.accepted_bytes += len(piece)
            outcome = slot.stitcher.feed(piece)
            all_lines.extend(outcome.lines)
            all_issues.extend(outcome.issues)
            if slot.stitcher.pending_bytes > self._config.max_session_buffer_bytes:
                raise IntakeBackpressureError(
                    f"session {session_id} pending line exceeded {self._config.max_session_buffer_bytes} bytes"
                )

        slot.lines_emitted += len(all_lines)
        slot.issues_seen += len(all_issues)
        return IntakeChunkBatch(
            session_id=slot.session_id,
            station_id=slot.station_id,
            matrix_version=slot.matrix_version,
            lines=tuple(all_lines),
            issues=tuple(all_issues),
            accepted_bytes=slot.accepted_bytes,
            pending_bytes=slot.staged_bytes + slot.stitcher.pending_bytes,
            bom_detected=slot.stitcher.bom_detected,
        )

    def finish_stream(self, session_id: str) -> IntakeChunkBatch:
        slot = self._require_slot(session_id)
        drained = self.drain_staged(session_id)
        eof_out = slot.stitcher.flush_eof()
        lines = drained.lines + eof_out.lines
        issues = drained.issues + eof_out.issues
        slot.lines_emitted += len(eof_out.lines)
        slot.issues_seen += len(eof_out.issues)
        slot.closed = True
        return IntakeChunkBatch(
            session_id=slot.session_id,
            station_id=slot.station_id,
            matrix_version=slot.matrix_version,
            lines=lines,
            issues=issues,
            accepted_bytes=slot.accepted_bytes,
            pending_bytes=0,
            bom_detected=slot.stitcher.bom_detected,
        )

    def evict_session(self, session_id: str, mark_aborted: bool = True) -> int:
        slot = self._require_slot(session_id, allow_closed=True)
        reclaimed = slot.staged_bytes + slot.stitcher.pending_bytes
        self._global_staged_bytes -= slot.staged_bytes
        slot.staged_chunks.clear()
        slot.staged_bytes = 0
        slot.closed = True
        if mark_aborted:
            rec = self._ledger.get_session(session_id)
            if rec.status == SessionStatus.ACTIVE:
                self._ledger.update_session_progress(
                    session_id=session_id,
                    consumed_bytes=slot.accepted_bytes,
                    last_stage=rec.last_stage,
                    status=SessionStatus.ABORTED,
                )
        return reclaimed
