from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .contracts import (
    InterlockMatrixVersion,
    LedgerError,
    MatrixNotFoundError,
    OptimisticLockError,
    QuarantineAuditEntry,
    SessionNotFoundError,
    SessionStatus,
    StepCommitReceipt,
    TicketSessionRecord,
    ValvePosition,
    ValveSnapshot,
)


class StationTicketLedger:
    """SQLite WAL ledger storing interlock matrices, valve snapshots, and ticket checkpoints."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS interlock_matrices (
                    station_id TEXT NOT NULL,
                    version_id TEXT NOT NULL,
                    revision_seq INTEGER NOT NULL,
                    config_json TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    parent_version_id TEXT,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (station_id, version_id)
                );

                CREATE TABLE IF NOT EXISTS valve_snapshots (
                    station_id TEXT PRIMARY KEY,
                    positions_json TEXT NOT NULL,
                    state_revision INTEGER NOT NULL,
                    active_matrix_version TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ticket_sessions (
                    session_id TEXT PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    pipe_segment TEXT NOT NULL,
                    matrix_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    last_stage TEXT NOT NULL,
                    consumed_bytes INTEGER NOT NULL DEFAULT 0,
                    committed_steps INTEGER NOT NULL DEFAULT 0,
                    quarantined_faults INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS committed_steps (
                    session_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    valve_id TEXT,
                    target_pos TEXT,
                    matrix_version TEXT NOT NULL,
                    state_revision INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    committed_at REAL NOT NULL,
                    PRIMARY KEY (session_id, idempotency_key)
                );

                CREATE TABLE IF NOT EXISTS quarantine_faults (
                    fault_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    station_id TEXT NOT NULL,
                    fault_code TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    line_no INTEGER NOT NULL,
                    byte_offset INTEGER NOT NULL,
                    raw_excerpt TEXT NOT NULL,
                    matrix_version TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_sessions_station_status
                    ON ticket_sessions(station_id, status);
                CREATE INDEX IF NOT EXISTS idx_faults_session
                    ON quarantine_faults(session_id, fault_id);
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _begin_immediate(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _row_to_matrix(self, row: sqlite3.Row) -> InterlockMatrixVersion:
        cfg = json.loads(row["config_json"])
        return InterlockMatrixVersion(
            station_id=row["station_id"],
            version_id=row["version_id"],
            revision_seq=int(row["revision_seq"]),
            max_diff_pressure_mpa=float(cfg["max_diff_pressure_mpa"]),
            min_pipe_pressure_mpa=float(cfg["min_pipe_pressure_mpa"]),
            max_pipe_pressure_mpa=float(cfg["max_pipe_pressure_mpa"]),
            vent_max_upstream_mpa=float(cfg["vent_max_upstream_mpa"]),
            bypass_pairs={str(k): str(v) for k, v in cfg["bypass_pairs"].items()},
            vent_isolation_map={str(k): [str(x) for x in v] for k, v in cfg["vent_isolation_map"].items()},
            allowed_valves=tuple(str(v) for v in cfg["allowed_valves"]),
            is_active=bool(row["is_active"]),
            parent_version_id=row["parent_version_id"],
            created_at=float(row["created_at"]),
        )

    def _row_to_session(self, row: sqlite3.Row) -> TicketSessionRecord:
        return TicketSessionRecord(
            session_id=row["session_id"],
            station_id=row["station_id"],
            pipe_segment=row["pipe_segment"],
            matrix_version=row["matrix_version"],
            status=SessionStatus(row["status"]),
            last_stage=row["last_stage"],
            consumed_bytes=int(row["consumed_bytes"]),
            committed_steps=int(row["committed_steps"]),
            quarantined_faults=int(row["quarantined_faults"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def bootstrap_station(
        self,
        matrix: InterlockMatrixVersion,
        initial_valves: dict[str, str],
    ) -> ValveSnapshot:
        matrix.validate()
        normalized_valves = {vid: ValvePosition.normalize(pos).value for vid, pos in initial_valves.items()}
        now = time.time()
        with self._lock:
            self._begin_immediate()
            try:
                existing = self._conn.execute(
                    "SELECT * FROM valve_snapshots WHERE station_id = ?",
                    (matrix.station_id,),
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT")
                    return ValveSnapshot(
                        station_id=existing["station_id"],
                        valve_positions=json.loads(existing["positions_json"]),
                        state_revision=int(existing["state_revision"]),
                        active_matrix_version=existing["active_matrix_version"],
                        updated_at=float(existing["updated_at"]),
                    )
                self._conn.execute(
                    """
                    INSERT INTO interlock_matrices (
                        station_id, version_id, revision_seq, config_json,
                        is_active, parent_version_id, created_at
                    ) VALUES (?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        matrix.station_id,
                        matrix.version_id,
                        matrix.revision_seq,
                        json.dumps(matrix.to_config_dict(), ensure_ascii=False, sort_keys=True),
                        matrix.parent_version_id,
                        now,
                    ),
                )
                self._conn.execute(
                    """
                    INSERT INTO valve_snapshots (
                        station_id, positions_json, state_revision, active_matrix_version, updated_at
                    ) VALUES (?, ?, 1, ?, ?)
                    """,
                    (
                        matrix.station_id,
                        json.dumps(normalized_valves, ensure_ascii=False, sort_keys=True),
                        matrix.version_id,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return ValveSnapshot(
            station_id=matrix.station_id,
            valve_positions=normalized_valves,
            state_revision=1,
            active_matrix_version=matrix.version_id,
            updated_at=now,
        )

    def publish_matrix_version(
        self,
        matrix: InterlockMatrixVersion,
    ) -> tuple[InterlockMatrixVersion, list[str]]:
        matrix.validate()
        now = time.time()
        with self._lock:
            self._begin_immediate()
            try:
                snap = self._conn.execute(
                    "SELECT active_matrix_version FROM valve_snapshots WHERE station_id = ?",
                    (matrix.station_id,),
                ).fetchone()
                if snap is None:
                    raise MatrixNotFoundError(f"station not initialized: {matrix.station_id}")
                parent_ver = matrix.parent_version_id or snap["active_matrix_version"]
                seq_row = self._conn.execute(
                    "SELECT COALESCE(MAX(revision_seq), 0) AS max_seq FROM interlock_matrices WHERE station_id = ?",
                    (matrix.station_id,),
                ).fetchone()
                next_seq = int(seq_row["max_seq"]) + 1
                self._conn.execute(
                    "UPDATE interlock_matrices SET is_active = 0 WHERE station_id = ?",
                    (matrix.station_id,),
                )
                self._conn.execute(
                    """
                    INSERT INTO interlock_matrices (
                        station_id, version_id, revision_seq, config_json,
                        is_active, parent_version_id, created_at
                    ) VALUES (?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        matrix.station_id,
                        matrix.version_id,
                        next_seq,
                        json.dumps(matrix.to_config_dict(), ensure_ascii=False, sort_keys=True),
                        parent_ver,
                        now,
                    ),
                )
                self._conn.execute(
                    "UPDATE valve_snapshots SET active_matrix_version = ?, updated_at = ? WHERE station_id = ?",
                    (matrix.version_id, now, matrix.station_id),
                )
                stale_rows = self._conn.execute(
                    """
                    SELECT session_id FROM ticket_sessions
                    WHERE station_id = ? AND status = ? AND matrix_version != ?
                    """,
                    (matrix.station_id, SessionStatus.ACTIVE.value, matrix.version_id),
                ).fetchall()
                invalidated = [str(r["session_id"]) for r in stale_rows]
                if invalidated:
                    self._conn.execute(
                        """
                        UPDATE ticket_sessions
                        SET status = ?, updated_at = ?
                        WHERE station_id = ? AND status = ? AND matrix_version != ?
                        """,
                        (
                            SessionStatus.STALE_INVALIDATED.value,
                            now,
                            matrix.station_id,
                            SessionStatus.ACTIVE.value,
                            matrix.version_id,
                        ),
                    )
                row = self._conn.execute(
                    "SELECT * FROM interlock_matrices WHERE station_id = ? AND version_id = ?",
                    (matrix.station_id, matrix.version_id),
                ).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_matrix(row), invalidated
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def rollback_matrix_version(
        self,
        station_id: str,
        target_version_id: str,
    ) -> tuple[InterlockMatrixVersion, list[str]]:
        now = time.time()
        with self._lock:
            self._begin_immediate()
            try:
                target = self._conn.execute(
                    "SELECT * FROM interlock_matrices WHERE station_id = ? AND version_id = ?",
                    (station_id, target_version_id),
                ).fetchone()
                if target is None:
                    raise MatrixNotFoundError(
                        f"cannot rollback: version {target_version_id} missing on {station_id}"
                    )
                self._conn.execute(
                    "UPDATE interlock_matrices SET is_active = 0 WHERE station_id = ?",
                    (station_id,),
                )
                self._conn.execute(
                    "UPDATE interlock_matrices SET is_active = 1 WHERE station_id = ? AND version_id = ?",
                    (station_id, target_version_id),
                )
                self._conn.execute(
                    "UPDATE valve_snapshots SET active_matrix_version = ?, updated_at = ? WHERE station_id = ?",
                    (target_version_id, now, station_id),
                )
                stale_rows = self._conn.execute(
                    """
                    SELECT session_id FROM ticket_sessions
                    WHERE station_id = ? AND status = ? AND matrix_version != ?
                    """,
                    (station_id, SessionStatus.ACTIVE.value, target_version_id),
                ).fetchall()
                invalidated = [str(r["session_id"]) for r in stale_rows]
                if invalidated:
                    self._conn.execute(
                        """
                        UPDATE ticket_sessions
                        SET status = ?, updated_at = ?
                        WHERE station_id = ? AND status = ? AND matrix_version != ?
                        """,
                        (
                            SessionStatus.STALE_INVALIDATED.value,
                            now,
                            station_id,
                            SessionStatus.ACTIVE.value,
                            target_version_id,
                        ),
                    )
                updated = self._conn.execute(
                    "SELECT * FROM interlock_matrices WHERE station_id = ? AND version_id = ?",
                    (station_id, target_version_id),
                ).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_matrix(updated), invalidated
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_active_matrix(self, station_id: str) -> InterlockMatrixVersion:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM interlock_matrices WHERE station_id = ? AND is_active = 1",
                (station_id,),
            ).fetchone()
            if row is None:
                raise MatrixNotFoundError(f"no active interlock matrix for {station_id}")
            return self._row_to_matrix(row)

    def get_matrix_version(self, station_id: str, version_id: str) -> InterlockMatrixVersion:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM interlock_matrices WHERE station_id = ? AND version_id = ?",
                (station_id, version_id),
            ).fetchone()
            if row is None:
                raise MatrixNotFoundError(f"interlock matrix {version_id} not found for {station_id}")
            return self._row_to_matrix(row)

    def list_matrix_versions(self, station_id: str) -> list[InterlockMatrixVersion]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM interlock_matrices WHERE station_id = ? ORDER BY revision_seq ASC",
                (station_id,),
            ).fetchall()
            return [self._row_to_matrix(r) for r in rows]

    def get_valve_snapshot(self, station_id: str) -> ValveSnapshot:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM valve_snapshots WHERE station_id = ?",
                (station_id,),
            ).fetchone()
            if row is None:
                raise MatrixNotFoundError(f"valve snapshot not found for {station_id}")
            return ValveSnapshot(
                station_id=row["station_id"],
                valve_positions=json.loads(row["positions_json"]),
                state_revision=int(row["state_revision"]),
                active_matrix_version=row["active_matrix_version"],
                updated_at=float(row["updated_at"]),
            )

    def open_session(
        self,
        session_id: str,
        station_id: str,
        pipe_segment: str,
    ) -> TicketSessionRecord:
        now = time.time()
        with self._lock:
            self._begin_immediate()
            try:
                active = self._conn.execute(
                    "SELECT version_id FROM interlock_matrices WHERE station_id = ? AND is_active = 1",
                    (station_id,),
                ).fetchone()
                if active is None:
                    raise MatrixNotFoundError(f"cannot open session; station {station_id} not found")
                existing = self._conn.execute(
                    "SELECT * FROM ticket_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if existing is not None:
                    raise LedgerError(f"session already exists: {session_id}")
                self._conn.execute(
                    """
                    INSERT INTO ticket_sessions (
                        session_id, station_id, pipe_segment, matrix_version,
                        status, last_stage, consumed_bytes, committed_steps,
                        quarantined_faults, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'INIT', 0, 0, 0, ?, ?)
                    """,
                    (
                        session_id,
                        station_id,
                        pipe_segment,
                        active["version_id"],
                        SessionStatus.ACTIVE.value,
                        now,
                        now,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM ticket_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_session(row)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_session(self, session_id: str) -> TicketSessionRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ticket_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                raise SessionNotFoundError(f"session not found: {session_id}")
            return self._row_to_session(row)

    def list_sessions(self, station_id: str | None = None) -> list[TicketSessionRecord]:
        with self._lock:
            if station_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM ticket_sessions ORDER BY created_at ASC, session_id ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM ticket_sessions WHERE station_id = ? ORDER BY created_at ASC, session_id ASC",
                    (station_id,),
                ).fetchall()
            return [self._row_to_session(r) for r in rows]

    def update_session_progress(
        self,
        session_id: str,
        consumed_bytes: int,
        last_stage: str,
        status: SessionStatus | None = None,
    ) -> TicketSessionRecord:
        now = time.time()
        with self._lock:
            self._begin_immediate()
            try:
                row = self._conn.execute(
                    "SELECT * FROM ticket_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    raise SessionNotFoundError(f"session not found: {session_id}")
                next_status = status.value if status is not None else row["status"]
                self._conn.execute(
                    """
                    UPDATE ticket_sessions
                    SET consumed_bytes = ?, last_stage = ?, status = ?, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (consumed_bytes, last_stage, next_status, now, session_id),
                )
                updated = self._conn.execute(
                    "SELECT * FROM ticket_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_session(updated)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def commit_valve_step(
        self,
        session_id: str,
        step_id: str,
        idempotency_key: str,
        tool: str,
        valve_id: str | None,
        target_pos: str | None,
        expected_revision: int,
        matrix_version: str,
        next_stage: str,
        payload: dict[str, Any],
        mark_signed_off: bool = False,
    ) -> StepCommitReceipt:
        now = time.time()
        norm_pos = ValvePosition.normalize(target_pos).value if target_pos is not None else None
        with self._lock:
            self._begin_immediate()
            try:
                existing = self._conn.execute(
                    "SELECT * FROM committed_steps WHERE session_id = ? AND idempotency_key = ?",
                    (session_id, idempotency_key),
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT")
                    return StepCommitReceipt(
                        session_id=existing["session_id"],
                        step_id=existing["step_id"],
                        idempotency_key=existing["idempotency_key"],
                        tool=existing["tool"],
                        valve_id=existing["valve_id"],
                        target_pos=existing["target_pos"],
                        matrix_version=existing["matrix_version"],
                        state_revision=int(existing["state_revision"]),
                        deduplicated=True,
                        payload=json.loads(existing["payload_json"]),
                    )
                sess = self._conn.execute(
                    "SELECT * FROM ticket_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if sess is None:
                    raise SessionNotFoundError(f"session not found: {session_id}")
                if sess["status"] != SessionStatus.ACTIVE.value:
                    raise OptimisticLockError(
                        f"session {session_id} is {sess['status']}, cannot commit step {step_id}"
                    )
                snap = self._conn.execute(
                    "SELECT * FROM valve_snapshots WHERE station_id = ?",
                    (sess["station_id"],),
                ).fetchone()
                if snap is None:
                    raise MatrixNotFoundError(f"valve snapshot missing for {sess['station_id']}")
                if snap["active_matrix_version"] != matrix_version or sess["matrix_version"] != matrix_version:
                    raise OptimisticLockError(
                        f"stale matrix version {matrix_version}; active is {snap['active_matrix_version']}"
                    )
                current_rev = int(snap["state_revision"])
                if current_rev != expected_revision:
                    raise OptimisticLockError(
                        f"state revision conflict on {sess['station_id']}: expected {expected_revision}, got {current_rev}"
                    )
                positions = json.loads(snap["positions_json"])
                if valve_id is not None and norm_pos is not None:
                    positions[valve_id] = norm_pos
                new_rev = current_rev + 1
                cur = self._conn.execute(
                    """
                    UPDATE valve_snapshots
                    SET positions_json = ?, state_revision = ?, updated_at = ?
                    WHERE station_id = ? AND state_revision = ?
                    """,
                    (
                        json.dumps(positions, ensure_ascii=False, sort_keys=True),
                        new_rev,
                        now,
                        sess["station_id"],
                        expected_revision,
                    ),
                )
                if cur.rowcount != 1:
                    raise OptimisticLockError(f"concurrent revision write on {sess['station_id']}")
                self._conn.execute(
                    """
                    INSERT INTO committed_steps (
                        session_id, idempotency_key, step_id, tool, valve_id,
                        target_pos, matrix_version, state_revision, payload_json, committed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        idempotency_key,
                        step_id,
                        tool,
                        valve_id,
                        norm_pos,
                        matrix_version,
                        new_rev,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        now,
                    ),
                )
                final_status = SessionStatus.SIGNED_OFF.value if mark_signed_off else sess["status"]
                self._conn.execute(
                    """
                    UPDATE ticket_sessions
                    SET committed_steps = committed_steps + 1,
                        last_stage = ?,
                        status = ?,
                        updated_at = ?
                    WHERE session_id = ?
                    """,
                    (next_stage, final_status, now, session_id),
                )
                self._conn.execute("COMMIT")
                return StepCommitReceipt(
                    session_id=session_id,
                    step_id=step_id,
                    idempotency_key=idempotency_key,
                    tool=tool,
                    valve_id=valve_id,
                    target_pos=norm_pos,
                    matrix_version=matrix_version,
                    state_revision=new_rev,
                    deduplicated=False,
                    payload=dict(payload),
                )
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def record_fault(
        self,
        session_id: str,
        station_id: str,
        fault_code: str,
        detail: str,
        line_no: int,
        byte_offset: int,
        raw_excerpt: str,
        matrix_version: str,
    ) -> QuarantineAuditEntry:
        now = time.time()
        excerpt = raw_excerpt[:240]
        with self._lock:
            self._begin_immediate()
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO quarantine_faults (
                        session_id, station_id, fault_code, detail,
                        line_no, byte_offset, raw_excerpt, matrix_version, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        station_id,
                        fault_code,
                        detail,
                        line_no,
                        byte_offset,
                        excerpt,
                        matrix_version,
                        now,
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE ticket_sessions
                    SET quarantined_faults = quarantined_faults + 1, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (now, session_id),
                )
                fault_id = int(cur.lastrowid)
                self._conn.execute("COMMIT")
                return QuarantineAuditEntry(
                    fault_id=fault_id,
                    session_id=session_id,
                    station_id=station_id,
                    fault_code=fault_code,
                    detail=detail,
                    line_no=line_no,
                    byte_offset=byte_offset,
                    raw_excerpt=excerpt,
                    matrix_version=matrix_version,
                    created_at=now,
                )
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_faults(self, session_id: str | None = None, limit: int = 100) -> list[QuarantineAuditEntry]:
        with self._lock:
            if session_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM quarantine_faults ORDER BY fault_id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM quarantine_faults WHERE session_id = ? ORDER BY fault_id ASC LIMIT ?",
                    (session_id, limit),
                ).fetchall()
            return [
                QuarantineAuditEntry(
                    fault_id=int(r["fault_id"]),
                    session_id=r["session_id"],
                    station_id=r["station_id"],
                    fault_code=r["fault_code"],
                    detail=r["detail"],
                    line_no=int(r["line_no"]),
                    byte_offset=int(r["byte_offset"]),
                    raw_excerpt=r["raw_excerpt"],
                    matrix_version=r["matrix_version"],
                    created_at=float(r["created_at"]),
                )
                for r in rows
            ]

    def list_committed_steps(self, session_id: str) -> list[StepCommitReceipt]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM committed_steps WHERE session_id = ? ORDER BY state_revision ASC",
                (session_id,),
            ).fetchall()
            return [
                StepCommitReceipt(
                    session_id=r["session_id"],
                    step_id=r["step_id"],
                    idempotency_key=r["idempotency_key"],
                    tool=r["tool"],
                    valve_id=r["valve_id"],
                    target_pos=r["target_pos"],
                    matrix_version=r["matrix_version"],
                    state_revision=int(r["state_revision"]),
                    deduplicated=False,
                    payload=json.loads(r["payload_json"]),
                )
                for r in rows
            ]
