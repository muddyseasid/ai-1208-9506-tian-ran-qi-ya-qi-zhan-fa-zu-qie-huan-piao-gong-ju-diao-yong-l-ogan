from __future__ import annotations

import base64
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from gas_valve_ticket.coordinator import (
    SwitchingTicketCoordinator,
    build_sample_ticket_frames,
    encode_ndjson_stream,
)
from gas_valve_ticket.http_api import create_http_server


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestCliAndHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.src_dir = Path(__file__).resolve().parents[1] / "src"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, *args: str) -> dict:
        env = {"PYTHONPATH": str(self.src_dir), "DATA_DIR": str(self.tmp_dir)}
        proc = subprocess.run(
            [sys.executable, "-m", "gas_valve_ticket.cli", *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        return json.loads(proc.stdout)

    def test_cli_demo_succeeds_and_verifies_invariance(self) -> None:
        out = self._run_cli("demo", "--data-dir", str(self.tmp_dir))
        self.assertTrue(out["ok"])
        self.assertTrue(out["invariance_verified"])
        self.assertEqual(out["final_stage"], "CLOSED")
        self.assertEqual(out["rollback_restored_version"], "IMX-2026.01")
        self.assertEqual(out["rollback_quarantined_count"], 1)

    def test_cli_bench_measures_throughput_and_memory(self) -> None:
        out = self._run_cli("bench", "--items", "120", "--data-dir", str(self.tmp_dir))
        self.assertTrue(out["ok"])
        self.assertGreaterEqual(out["items_processed"], 120)
        self.assertGreater(out["throughput_frames_per_sec"], 10.0)
        self.assertLess(out["wall_seconds"], 5.0)
        self.assertGreater(out["peak_memory_kb"], 0.0)

    def test_cli_fuzz_verifies_randomized_splits_and_quarantines_faults(self) -> None:
        out = self._run_cli("fuzz", "--seed", "17", "--iterations", "6", "--data-dir", str(self.tmp_dir))
        self.assertTrue(out["ok"])
        self.assertEqual(out["invariance_passes"], 6)
        self.assertGreaterEqual(out["distinct_fault_codes"], 5)

    def test_http_healthz_routes_and_station_state(self) -> None:
        coord = SwitchingTicketCoordinator(self.tmp_dir / "http1.db")
        server = create_http_server("127.0.0.1", 0, coord)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            st_h, body_h = _http_json(f"http://127.0.0.1:{port}/healthz")
            self.assertEqual(st_h, 200)
            self.assertTrue(body_h["ok"])

            st_r, body_r = _http_json(f"http://127.0.0.1:{port}/routes")
            self.assertEqual(st_r, 200)
            self.assertGreaterEqual(len(body_r["routes"]), 6)

            st_s, body_s = _http_json(f"http://127.0.0.1:{port}/api/v1/stations/ST-ZHONGWEI-01/state")
            self.assertEqual(st_s, 200)
            self.assertEqual(body_s["active_matrix"]["version_id"], "IMX-2026.01")
            self.assertEqual(body_s["snapshot"]["valve_positions"]["MV-IN-101"], "CLOSED")
        finally:
            server.shutdown()
            server.server_close()
            coord.close()

    def test_http_streaming_session_split_chunks_and_fault_query(self) -> None:
        coord = SwitchingTicketCoordinator(self.tmp_dir / "http2.db")
        server = create_http_server("127.0.0.1", 0, coord)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            st_o, body_o = _http_json(
                f"http://127.0.0.1:{port}/api/v1/sessions",
                method="POST",
                payload={"session_id": "http-tk-01", "station_id": "ST-ZHONGWEI-01", "pipe_segment": "SEG-A"},
            )
            self.assertEqual(st_o, 201)
            self.assertEqual(body_o["binding"]["matrix_version"], "IMX-2026.01")

            payload = encode_ndjson_stream(build_sample_ticket_frames(include_interlock_fault=True), with_bom=True)
            mid = len(payload) // 2
            st_c1, _ = _http_json(
                f"http://127.0.0.1:{port}/api/v1/sessions/http-tk-01/chunks",
                method="POST",
                payload={"chunk_b64": base64.b64encode(payload[:mid]).decode("ascii")},
            )
            self.assertEqual(st_c1, 200)

            st_c2, body_c2 = _http_json(
                f"http://127.0.0.1:{port}/api/v1/sessions/http-tk-01/chunks",
                method="POST",
                payload={"chunk_b64": base64.b64encode(payload[mid:]).decode("ascii"), "finish": True},
            )
            self.assertEqual(st_c2, 200)
            self.assertEqual(body_c2["stage"], "CLOSED")

            st_g, body_g = _http_json(f"http://127.0.0.1:{port}/api/v1/sessions/http-tk-01")
            self.assertEqual(st_g, 200)
            self.assertEqual(len(body_g["emitted_events"]), 7)
            self.assertEqual(body_g["fault_summary"]["total_faults"], 1)

            st_f, body_f = _http_json(f"http://127.0.0.1:{port}/api/v1/faults?session_id=http-tk-01")
            self.assertEqual(st_f, 200)
            self.assertEqual(body_f["count"], 1)
        finally:
            server.shutdown()
            server.server_close()
            coord.close()

    def test_http_matrix_publish_and_rollback_endpoints(self) -> None:
        coord = SwitchingTicketCoordinator(self.tmp_dir / "http3.db")
        server = create_http_server("127.0.0.1", 0, coord)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            st_p, body_p = _http_json(
                f"http://127.0.0.1:{port}/api/v1/stations/ST-ZHONGWEI-01/matrix",
                method="POST",
                payload={"version_id": "IMX-2026.02", "max_diff_pressure_mpa": 0.25},
            )
            self.assertEqual(st_p, 201)
            self.assertEqual(body_p["active_matrix"]["version_id"], "IMX-2026.02")

            _http_json(
                f"http://127.0.0.1:{port}/api/v1/sessions",
                method="POST",
                payload={"session_id": "http-staged-v2", "station_id": "ST-ZHONGWEI-01", "staged_mode": True},
            )
            chunk = (
                '{"step_id":"S1","stage":"PREPARE","tool":"inspect_pressure","valve_id":"MV-IN-101","upstream_mpa":6.5,"downstream_mpa":6.3}\n'
                '{"step_id":"S2","stage":"DEPRESSURIZE","tool":"open_bypass","valve_id":"BV-101","target_pos":"OPEN"}\n'
            )
            _http_json(
                f"http://127.0.0.1:{port}/api/v1/sessions/http-staged-v2/chunks",
                method="POST",
                payload={"chunk_text": chunk},
            )

            st_rb, body_rb = _http_json(
                f"http://127.0.0.1:{port}/api/v1/stations/ST-ZHONGWEI-01/matrix/rollback",
                method="POST",
                payload={"target_version_id": "IMX-2026.01"},
            )
            self.assertEqual(st_rb, 200)
            self.assertEqual(body_rb["active_matrix"]["version_id"], "IMX-2026.01")
            self.assertEqual(body_rb["invalidated_sessions"], ["http-staged-v2"])
            self.assertEqual(len(body_rb["quarantined_steps"]), 1)
        finally:
            server.shutdown()
            server.server_close()
            coord.close()


if __name__ == "__main__":
    unittest.main()
