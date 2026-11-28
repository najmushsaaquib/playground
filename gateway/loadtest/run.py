#!/usr/bin/env python3
"""
Builds the upstream and both gateways, starts them, sends the same traffic to each, and prints
one table. Python standard library only.

    python3 loadtest/run.py                    # 2,000 req/s, 10 s per scenario
    python3 loadtest/run.py --rps 500 --seconds 5

Traffic is paced (open loop): requests leave on a schedule whether or not the last one came
back, the way real clients behave. That needs enough workers to keep `rps × latency` requests
in flight at once (Little's law), so the worker count comes from the slowest scenario.
"""

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
SECRET = b"lab-secret"
PORTS = {"direct": 9000, "java": 8081, "go": 8082}
RATE = 100  # per client per second, the gateways' limit


# ── tokens ─────────────────────────────────────────────────────────────────────────────────

def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def token(sub: str, ttl: int = 3600) -> str:
    payload = b64(f"{sub}:{int(time.time()) + ttl}".encode())
    sig = b64(hmac.new(SECRET, payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


# ── processes ──────────────────────────────────────────────────────────────────────────────

def build() -> None:
    BIN.mkdir(exist_ok=True)
    steps = [
        ["go", "build", "-o", str(BIN / "upstream"), "./upstream"],
        ["go", "build", "-o", str(BIN / "gateway-go"), "./go"],
        ["javac", "-d", str(BIN / "java"), "java/Gateway.java"],
    ]
    for cmd in steps:
        print("·", " ".join(cmd), file=sys.stderr)
        subprocess.run(cmd, cwd=ROOT, check=True)


def start() -> list[subprocess.Popen]:
    common = {**os.environ, "SECRET": SECRET.decode(), "RATE": str(RATE), "BURST": str(RATE)}
    cmds = {
        "direct": [str(BIN / "upstream")],
        "go": [str(BIN / "gateway-go")],
        "java": ["java", "-cp", str(BIN / "java"), "Gateway"],
    }
    procs = []
    for name, cmd in cmds.items():
        env = {**common, "PORT": str(PORTS[name])}
        procs.append(subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    for name, port in PORTS.items():
        wait_for(port, name)
    return procs


def wait_for(port: int, name: str, timeout: float = 15) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.1)
    raise SystemExit(f"{name} did not start on :{port}")


# ── load ───────────────────────────────────────────────────────────────────────────────────

def load(port: int, path: str, tokens: list[str], rps: float, seconds: float) -> list[tuple]:
    """Each worker sends at rps/len(tokens) with its own token and keep-alive connection."""
    workers = len(tokens)
    interval = workers / rps
    start = time.perf_counter() + 0.2
    end = start + seconds
    results: list[list[tuple]] = [[] for _ in range(workers)]

    def worker(i: int) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {"Authorization": f"Bearer {tokens[i]}"}
        due = start + interval * i / workers  # spread the workers across one interval
        out = results[i]
        while due < end:
            wait = due - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            t0 = time.perf_counter()
            try:
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                resp.read()
                out.append((resp.status, (time.perf_counter() - t0) * 1000, resp.getheader("Server-Timing")))
            except (OSError, http.client.HTTPException):
                out.append((0, (time.perf_counter() - t0) * 1000, None))
                conn.close()
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            due += interval
        conn.close()

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return [r for rs in results for r in rs]


def pct(sorted_values: list[float], p: float) -> float:
    if not sorted_values:
        return float("nan")
    k = max(0, min(len(sorted_values) - 1, math.ceil(p / 100 * len(sorted_values)) - 1))
    return sorted_values[k]


def summarise(results: list[tuple], seconds: float) -> dict:
    lat = sorted(r[1] for r in results)
    statuses: dict[int, int] = {}
    steps: dict[str, list[float]] = {}
    for status, _, timing in results:
        statuses[status] = statuses.get(status, 0) + 1
        for part in (timing or "").split(","):
            name, _, dur = part.strip().partition(";dur=")
            if dur:
                steps.setdefault(name, []).append(float(dur))
    return {
        "requests": len(results),
        "rps": len(results) / seconds,
        "p50": pct(lat, 50),
        "p90": pct(lat, 90),
        "p99": pct(lat, 99),
        "statuses": dict(sorted(statuses.items())),
        # the gateway's own measurement of each step, median, in ms
        "steps": {k: pct(sorted(v), 50) for k, v in steps.items()},
    }


# ── scenarios ──────────────────────────────────────────────────────────────────────────────

def scenarios(workers: int) -> list[dict]:
    def clients(tag: str) -> list[str]:
        return [token(f"{tag}-{i}") for i in range(workers)]

    return [
        {"name": "Passes, service 0 ms", "path": "/orders/42?delay=0",
         "targets": ["direct", "java", "go"], "tokens": lambda: clients("fast")},
        {"name": "Passes, service 40 ms", "path": "/orders/42?delay=40",
         "targets": ["direct", "java", "go"], "tokens": lambda: clients("slow")},
        {"name": "Bad token → 401", "path": "/orders/42",
         "targets": ["java", "go"], "tokens": lambda: [token("x")[:-2] + "AA"] * workers},
        # one client sends everything, so it blows through its 100 req/s at once
        {"name": "Over the limit → 429", "path": "/orders/42?delay=0",
         "targets": ["java", "go"], "tokens": lambda: [token("noisy")] * workers},
    ]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rps", type=float, default=2000)
    ap.add_argument("--seconds", type=float, default=10)
    ap.add_argument("--warmup", type=float, default=10, help="seconds per target, so the JIT and connections are warm")
    ap.add_argument("--skip-build", action="store_true")
    ap.add_argument("--json", type=Path, help="also write the raw summary here")
    args = ap.parse_args()

    # Little's law: in flight = rps × latency. Size the pool for the slowest scenario (~40 ms)
    # with headroom, and keep each client under the gateways' limit.
    workers = max(math.ceil(args.rps * 0.040 * 2), math.ceil(args.rps / (RATE * 0.8)))
    if not args.skip_build:
        build()
    procs = start()
    try:
        print(f"· warming up ({args.warmup:.0f} s per target)", file=sys.stderr)
        for name in ("direct", "java", "go"):
            load(PORTS[name], "/orders/1?delay=0", [token(f"warm-{name}-{i}") for i in range(workers)],
                 args.rps, args.warmup)

        report = []
        for sc in scenarios(workers):
            for target in sc["targets"]:
                print(f"· {sc['name']}: {target}", file=sys.stderr)
                res = load(PORTS[target], sc["path"], sc["tokens"](), args.rps, args.seconds)
                report.append({"scenario": sc["name"], "target": target, **summarise(res, args.seconds)})
                time.sleep(1)  # let buckets refill and sockets settle
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=5)

    print_table(report, args, workers)
    if args.json:
        args.json.write_text(json.dumps({"rps": args.rps, "seconds": args.seconds, "workers": workers,
                                         "results": report}, indent=2))


def print_table(report: list[dict], args, workers: int) -> None:
    direct = {r["scenario"]: r for r in report if r["target"] == "direct"}
    print(f"\n{args.rps:,.0f} req/s for {args.seconds:.0f} s per row · {workers} workers · "
          f"latency seen by the client, in ms\n")
    print("| Scenario | Target | Sent/s | p50 | p90 | p99 | Added at p50 | Gateway's own steps (median) | Statuses |")
    print("|---|---|--:|--:|--:|--:|--:|---|---|")
    for r in report:
        base = direct.get(r["scenario"])
        added = f"{r['p50'] - base['p50']:+.2f}" if base and r["target"] != "direct" else "–"
        steps = " · ".join(f"{k} {v:.3f}" for k, v in r["steps"].items()) or "–"
        statuses = ", ".join(f"{k}×{v:,}" for k, v in r["statuses"].items())
        print(f"| {r['scenario']} | {r['target']} | {r['rps']:,.0f} | {r['p50']:.2f} | {r['p90']:.2f} | {r['p99']:.2f} "
              f"| {added} | {steps} | {statuses} |")


if __name__ == "__main__":
    main()
