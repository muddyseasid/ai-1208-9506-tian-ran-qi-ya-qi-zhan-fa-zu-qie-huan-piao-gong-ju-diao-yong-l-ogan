from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

from .coordinator import (
    SwitchingTicketCoordinator,
    build_sample_ticket_frames,
    encode_ndjson_stream,
    verify_chunk_invariance,
)
from .http_api import create_http_server
from .station_ticket_ledger.contracts import InterlockMatrixVersion


def default_data_dir() -> Path:
    env_dir = os.environ.get("DATA_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(tempfile.gettempdir()) / "gas_valve_ticket"


def run_demo(data_dir: Path) -> dict[str, Any]:
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / f"demo_{int(time.time() * 1000)}.db"
    coord = SwitchingTicketCoordinator(db_path)
    try:
        frames = build_sample_ticket_frames(include_interlock_fault=True)
        payload = encode_ndjson_stream(frames, with_bom=True)
        coord.open_session("demo-zw-001", "ST-ZHONGWEI-01", "W1-COMP-INLET")
        rng = random.Random(2026)
        pos = 0
        chunk_count = 0
        while pos < len(payload):
            step = rng.randint(1, 13)
            coord.feed_bytes("demo-zw-001", payload[pos : pos + step])
            pos += step
            chunk_count += 1
        coord.finish_session("demo-zw-001")
        overview = coord.get_session_overview("demo-zw-001")
        snap = coord.ledger.get_valve_snapshot("ST-ZHONGWEI-01")

        # Demonstrate version publish + rollback isolating uncommitted staged actuation
        cur_matrix = coord.ledger.get_active_matrix("ST-ZHONGWEI-01")
        v2_matrix = InterlockMatrixVersion(
            station_id=cur_matrix.station_id,
            version_id="IMX-2026.02",
            revision_seq=cur_matrix.revision_seq + 1,
            max_diff_pressure_mpa=0.25,
            min_pipe_pressure_mpa=cur_matrix.min_pipe_pressure_mpa,
            max_pipe_pressure_mpa=cur_matrix.max_pipe_pressure_mpa,
            vent_max_upstream_mpa=cur_matrix.vent_max_upstream_mpa,
            bypass_pairs=dict(cur_matrix.bypass_pairs),
            vent_isolation_map={k: list(v) for k, v in cur_matrix.vent_isolation_map.items()},
            allowed_valves=cur_matrix.allowed_valves,
            is_active=True,
            parent_version_id=cur_matrix.version_id,
        )
        coord.publish_matrix_version(v2_matrix)
        coord.open_session("demo-staged-v2", "ST-ZHONGWEI-01", "W1-BYPASS-02", staged_mode=True)
        staged_payload = encode_ndjson_stream(
            [
                {
                    "step_id": "STG-01",
                    "stage": "PREPARE",
                    "tool": "inspect_pressure",
                    "station_id": "ST-ZHONGWEI-01",
                    "valve_id": "MV-OUT-102",
                    "upstream_mpa": 6.40,
                    "downstream_mpa": 6.12,
                    "idem_key": "stg-01",
                },
                {
                    "step_id": "STG-02",
                    "stage": "DEPRESSURIZE",
                    "tool": "open_bypass",
                    "station_id": "ST-ZHONGWEI-01",
                    "valve_id": "BV-102",
                    "target_pos": "OPEN",
                    "upstream_mpa": 6.40,
                    "downstream_mpa": 6.12,
                    "idem_key": "stg-02",
                },
            ],
            with_bom=False,
        )
        coord.feed_bytes("demo-staged-v2", staged_payload)
        restored, invalidated, quarantined = coord.rollback_matrix_version("ST-ZHONGWEI-01", "IMX-2026.01")
        invariance = verify_chunk_invariance(payload, seed=2026)

        return {
            "ok": True,
            "station_id": "ST-ZHONGWEI-01",
            "chunks_fed": chunk_count,
            "emitted_event_count": len(overview["emitted_events"]),
            "committed_step_count": len(overview["committed_steps"]),
            "fault_count": overview["fault_summary"]["total_faults"],
            "final_stage": overview["stage"],
            "valve_positions": snap.valve_positions,
            "invariance_verified": invariance["invariance_verified"],
            "rollback_restored_version": restored.version_id,
            "rollback_invalidated_sessions": invalidated,
            "rollback_quarantined_count": len(quarantined),
        }
    finally:
        coord.close()


def run_bench(items: int, data_dir: Path) -> dict[str, Any]:
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / f"bench_{int(time.time() * 1000)}.db"
    coord = SwitchingTicketCoordinator(db_path)
    rng = random.Random(9506)
    base_frames = build_sample_ticket_frames(include_interlock_fault=False)
    frames_per_ticket = len(base_frames)
    tickets_needed = max(1, (items + frames_per_ticket - 1) // frames_per_ticket)

    latencies_ms: list[float] = []
    total_frames = 0
    total_bytes = 0
    total_events = 0

    tracemalloc.start()
    t_start = time.perf_counter()
    try:
        for t_idx in range(tickets_needed):
            sid = f"bench-tk-{t_idx:04d}"
            coord.open_session(sid, "ST-ZHONGWEI-01", f"SEG-{t_idx % 4}")
            ticket_frames = [
                {
                    **frame,
                    "step_id": f"B{t_idx:04d}-S{f_idx:02d}",
                    "idem_key": f"b-{t_idx:04d}-{f_idx:02d}",
                }
                for f_idx, frame in enumerate(base_frames)
            ]
            # Alternate opening and closing MV-IN-101 across tickets so interlock stays valid
            if t_idx % 2 == 1:
                ticket_frames[3]["tool"] = "close_main_valve"
                ticket_frames[3]["target_pos"] = "CLOSED"
            payload = encode_ndjson_stream(ticket_frames, with_bom=(t_idx % 5 == 0))
            total_bytes += len(payload)
            t0 = time.perf_counter()
            pos = 0
            while pos < len(payload):
                step = rng.randint(5, 31)
                rep = coord.feed_bytes(sid, payload[pos : pos + step])
                total_events += len(rep.events)
                pos += step
            fin = coord.finish_session(sid)
            total_events += len(fin.events)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(elapsed_ms / frames_per_ticket)
            total_frames += frames_per_ticket
            if total_frames >= items:
                break
        wall_sec = max(time.perf_counter() - t_start, 1e-6)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        coord.close()

    latencies_ms.sort()
    p95_idx = min(len(latencies_ms) - 1, int(len(latencies_ms) * 0.95))
    return {
        "ok": True,
        "items_processed": total_frames,
        "bytes_processed": total_bytes,
        "events_emitted": total_events,
        "wall_seconds": round(wall_sec, 4),
        "throughput_frames_per_sec": round(total_frames / wall_sec, 2),
        "throughput_kb_per_sec": round((total_bytes / 1024.0) / wall_sec, 2),
        "p95_frame_latency_ms": round(latencies_ms[p95_idx], 4),
        "peak_memory_kb": round(peak_bytes / 1024.0, 2),
    }


def run_fuzz(seed: int, iterations: int, data_dir: Path) -> dict[str, Any]:
    data_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    invariance_passes = 0
    quarantine_by_code: dict[str, int] = {}

    adversarial_cases = [
        b"\xef\xbb\xbf" + json.dumps(
            {
                "step_id": "FZ-01",
                "stage": "PREPARE",
                "tool": "inspect_pressure",
                "station_id": "ST-ZHONGWEI-01",
                "station_name": "霍尔果斯压气站P\u0301🔥",
                "valve_id": "MV-IN-101",
                "upstream_mpa": 6.2,
                "downstream_mpa": 6.0,
                "idem_key": "fz-01",
            },
            ensure_ascii=False,
        ).encode("utf-8") + b"\n"
        + b'{"step_id":"FZ-BAD-JSON","stage":"PREPARE","tool":"inspect_pressure"\n'
        + '{"step_id":"FZ-GB","stage":"PREPARE","tool":"station_memo","station_id":"ST-ZHONGWEI-01","remark":"旧终端站场巡检正常"}\n'.encode("gb18030")
        + b"\xff\xfe\xfd\n"
        + b'{"step_id":"FZ-DEEP","a":' + (b"[" * 24) + b"1" + (b"]" * 24) + b"}\n"
        + json.dumps(
            {
                "step_id": "FZ-UNK",
                "stage": "DEPRESSURIZE",
                "tool": "open_bypass",
                "station_id": "ST-ZHONGWEI-01",
                "valve_id": "BV-999-UNKNOWN",
                "upstream_mpa": 6.2,
                "downstream_mpa": 6.0,
                "idem_key": "fz-unk",
            }
        ).encode("utf-8") + b"\n"
        + json.dumps(
            {
                "step_id": "FZ-JUMP",
                "stage": "SWITCH",
                "tool": "open_main_valve",
                "station_id": "ST-ZHONGWEI-01",
                "valve_id": "MV-IN-101",
                "upstream_mpa": 6.2,
                "downstream_mpa": 6.0,
                "idem_key": "fz-jump",
            }
        ).encode("utf-8") + b"\n"
        + b'{"step_id":"FZ-TRUNC","stage":"PREPARE","tool":"station_memo","remark":"\xe4\xb8',
    ]

    for idx in range(iterations):
        base = build_sample_ticket_frames(ticket_prefix=f"FZ{idx}", include_interlock_fault=(idx % 2 == 0))
        payload = encode_ndjson_stream(base, with_bom=(idx % 2 == 0))
        if idx % 3 == 0:
            payload += adversarial_cases[0]
        inv = verify_chunk_invariance(payload, seed=seed + idx)
        if inv["invariance_verified"]:
            invariance_passes += 1

        db_path = data_dir / f"fuzz_{seed}_{idx}.db"
        coord = SwitchingTicketCoordinator(db_path)
        try:
            sid = f"fuzz-sess-{idx}"
            coord.open_session(sid, "ST-ZHONGWEI-01", "SEG-FUZZ")
            sample = adversarial_cases[0]
            pos = 0
            while pos < len(sample):
                step = rng.randint(1, 11)
                rep = coord.feed_bytes(sid, sample[pos : pos + step])
                for flt in rep.faults:
                    quarantine_by_code[flt.fault_code] = quarantine_by_code.get(flt.fault_code, 0) + 1
                pos += step
            fin = coord.finish_session(sid)
            for flt in fin.faults:
                quarantine_by_code[flt.fault_code] = quarantine_by_code.get(flt.fault_code, 0) + 1
        finally:
            coord.close()
            for suffix in ("", "-wal", "-shm"):
                p = Path(str(db_path) + suffix)
                if p.exists():
                    p.unlink()

    return {
        "ok": invariance_passes == iterations,
        "seed": seed,
        "iterations": iterations,
        "invariance_passes": invariance_passes,
        "quarantine_counts": quarantine_by_code,
        "distinct_fault_codes": len(quarantine_by_code),
    }


def run_serve(host: str, port: int, data_dir: Path) -> int:
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "gas_valve_ticket.db"
    coord = SwitchingTicketCoordinator(db_path)
    server = create_http_server(host, port, coord)
    try:
        print(
            json.dumps(
                {
                    "ok": True,
                    "event": "server_started",
                    "host": host,
                    "port": server.server_address[1],
                    "db_path": str(db_path),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        coord.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gas_valve_ticket",
        description="Natural gas compressor station valve switching ticket stream parser and interlock guard",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run end-to-end switching ticket demonstration")
    p_demo.add_argument("--data-dir", type=Path, default=default_data_dir())

    p_bench = sub.add_parser("bench", help="Run streaming throughput and memory benchmark")
    p_bench.add_argument("--items", type=int, default=600)
    p_bench.add_argument("--data-dir", type=Path, default=default_data_dir())

    p_fuzz = sub.add_parser("fuzz", help="Run randomized chunk-split equivalence and adversarial fuzzing")
    p_fuzz.add_argument("--seed", type=int, default=42)
    p_fuzz.add_argument("--iterations", type=int, default=40)
    p_fuzz.add_argument("--data-dir", type=Path, default=default_data_dir())

    p_serve = sub.add_parser("serve", help="Start HTTP API server")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--data-dir", type=Path, default=default_data_dir())

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "demo":
        res = run_demo(args.data_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.command == "bench":
        res = run_bench(args.items, args.data_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.command == "fuzz":
        res = run_fuzz(args.seed, args.iterations, args.data_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.command == "serve":
        return run_serve(args.host, args.port, args.data_dir)
    return 1


if __name__ == "__main__":
    sys.exit(main())
