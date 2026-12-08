from __future__ import annotations

import base64
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .compressor_pipe_intake.contracts import IntakeBackpressureError, IntakeSessionError
from .coordinator import SwitchingTicketCoordinator
from .station_ticket_ledger.contracts import (
    InterlockMatrixVersion,
    LedgerError,
    MatrixNotFoundError,
    SessionNotFoundError,
)

ROUTES_CATALOG = [
    {"method": "GET", "path": "/healthz", "summary": "Service liveness and SQLite WAL status"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP endpoints"},
    {"method": "GET", "path": "/api/v1/stations/{station_id}/state", "summary": "Station valve snapshot and interlock versions"},
    {"method": "POST", "path": "/api/v1/stations/{station_id}/matrix", "summary": "Publish new interlock matrix version"},
    {"method": "POST", "path": "/api/v1/stations/{station_id}/matrix/rollback", "summary": "Rollback active interlock matrix version"},
    {"method": "POST", "path": "/api/v1/sessions", "summary": "Open pipe segment switching ticket session"},
    {"method": "GET", "path": "/api/v1/sessions/{session_id}", "summary": "Inspect session events, commits, and faults"},
    {"method": "POST", "path": "/api/v1/sessions/{session_id}/chunks", "summary": "Feed streaming NDJSON chunk into session"},
    {"method": "GET", "path": "/api/v1/faults", "summary": "List quarantined faults across sessions"},
]


class ValveTicketHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], coordinator: SwitchingTicketCoordinator) -> None:
        self.coordinator = coordinator
        super().__init__(server_address, ValveTicketRequestHandler)


class ValveTicketRequestHandler(BaseHTTPRequestHandler):
    server: ValveTicketHttpServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON request body must be an object")
        return data

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        coord = self.server.coordinator

        try:
            if path == "/healthz":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "service": "gas_valve_ticket",
                        "db_path": str(coord.ledger.db_path),
                    },
                )
                return

            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"ok": True, "routes": ROUTES_CATALOG})
                return

            if path == "/api/v1/faults":
                sid = query.get("session_id", [None])[0]
                limit = int(query.get("limit", ["100"])[0])
                faults = coord.ledger.list_faults(session_id=sid, limit=limit)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "count": len(faults), "faults": [f.to_dict() for f in faults]},
                )
                return

            parts = [p for p in path.split("/") if p]
            if len(parts) == 5 and parts[:3] == ["api", "v1", "stations"] and parts[4] == "state":
                station_id = parts[3]
                snap = coord.ledger.get_valve_snapshot(station_id)
                active = coord.ledger.get_active_matrix(station_id)
                versions = coord.ledger.list_matrix_versions(station_id)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "snapshot": snap.to_dict(),
                        "active_matrix": active.to_dict(),
                        "versions": [v.to_dict() for v in versions],
                    },
                )
                return

            if len(parts) == 4 and parts[:3] == ["api", "v1", "sessions"]:
                overview = coord.get_session_overview(parts[3])
                self._send_json(HTTPStatus.OK, {"ok": True, **overview})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"route not found: {path}"})
        except (MatrixNotFoundError, SessionNotFoundError) as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
        except (ValueError, KeyError, LedgerError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        parts = [p for p in path.split("/") if p]
        coord = self.server.coordinator

        try:
            body = self._read_json_body()

            if path == "/api/v1/sessions":
                session_id = str(body["session_id"])
                station_id = str(body.get("station_id", "ST-ZHONGWEI-01"))
                pipe_segment = str(body.get("pipe_segment", "SEG-MAIN-01"))
                staged_mode = bool(body.get("staged_mode", False))
                binding = coord.open_session(
                    session_id=session_id,
                    station_id=station_id,
                    pipe_segment=pipe_segment,
                    staged_mode=staged_mode,
                )
                self._send_json(HTTPStatus.CREATED, {"ok": True, "binding": binding.to_dict()})
                return

            if len(parts) == 5 and parts[:3] == ["api", "v1", "sessions"] and parts[4] == "chunks":
                session_id = parts[3]
                if "chunk_b64" in body:
                    raw = base64.b64decode(str(body["chunk_b64"]))
                elif "chunk_text" in body:
                    raw = str(body["chunk_text"]).encode("utf-8")
                else:
                    raw = b""
                feed_rep = coord.feed_bytes(session_id, raw) if raw else None
                events = list(feed_rep.events) if feed_rep else []
                faults = list(feed_rep.faults) if feed_rep else []
                if bool(body.get("flush", False)):
                    flushed = coord.flush_actuations(session_id)
                    events.extend(flushed.events)
                    faults.extend(flushed.faults)
                if bool(body.get("finish", False)):
                    finished = coord.finish_session(session_id)
                    events.extend(finished.events)
                    faults.extend(finished.faults)
                overview = coord.get_session_overview(session_id)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "session_id": session_id,
                        "events": [e.to_dict() for e in events],
                        "faults": [f.to_dict() for f in faults],
                        "buffered_actuations": overview["buffered_actuations"],
                        "stage": overview["stage"],
                    },
                )
                return

            if len(parts) == 5 and parts[:3] == ["api", "v1", "stations"] and parts[4] == "matrix":
                station_id = parts[3]
                current = coord.ledger.get_active_matrix(station_id)
                new_matrix = InterlockMatrixVersion(
                    station_id=station_id,
                    version_id=str(body["version_id"]),
                    revision_seq=current.revision_seq + 1,
                    max_diff_pressure_mpa=float(body.get("max_diff_pressure_mpa", current.max_diff_pressure_mpa)),
                    min_pipe_pressure_mpa=float(body.get("min_pipe_pressure_mpa", current.min_pipe_pressure_mpa)),
                    max_pipe_pressure_mpa=float(body.get("max_pipe_pressure_mpa", current.max_pipe_pressure_mpa)),
                    vent_max_upstream_mpa=float(body.get("vent_max_upstream_mpa", current.vent_max_upstream_mpa)),
                    bypass_pairs=dict(body.get("bypass_pairs", current.bypass_pairs)),
                    vent_isolation_map=dict(body.get("vent_isolation_map", current.vent_isolation_map)),
                    allowed_valves=tuple(body.get("allowed_valves", current.allowed_valves)),
                    is_active=True,
                    parent_version_id=current.version_id,
                )
                saved, invalidated, quarantined = coord.publish_matrix_version(new_matrix)
                self._send_json(
                    HTTPStatus.CREATED,
                    {
                        "ok": True,
                        "active_matrix": saved.to_dict(),
                        "invalidated_sessions": invalidated,
                        "quarantined_steps": [q.to_dict() for q in quarantined],
                    },
                )
                return

            if len(parts) == 6 and parts[:3] == ["api", "v1", "stations"] and parts[4:] == ["matrix", "rollback"]:
                station_id = parts[3]
                target_version = str(body["target_version_id"])
                restored, invalidated, quarantined = coord.rollback_matrix_version(station_id, target_version)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "active_matrix": restored.to_dict(),
                        "invalidated_sessions": invalidated,
                        "quarantined_steps": [q.to_dict() for q in quarantined],
                    },
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"route not found: {path}"})
        except IntakeBackpressureError as exc:
            self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": str(exc)})
        except (MatrixNotFoundError, SessionNotFoundError) as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
        except (ValueError, KeyError, json.JSONDecodeError, IntakeSessionError, LedgerError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})


def create_http_server(
    host: str,
    port: int,
    coordinator: SwitchingTicketCoordinator,
) -> ValveTicketHttpServer:
    return ValveTicketHttpServer((host, port), coordinator)
