#!/usr/bin/env python3
"""Latency benchmark: `python3 -I devbridge/agy_hook.py` vs `devbridge-guard`.

Usage: python3 scripts/bench_guard.py [-n 50] [--bin rust/devbridge-guard/target/release/devbridge-guard]

Runs every scenario N times per implementation in a throw-away state directory
(generic sample ownership, never the real deployment's state) and prints
mean / p50 / p95 wall-clock latency per spawn plus the binary size.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OWN = {
    "version": 1,
    "control_domain": "global",
    "domains": {
        "global": {"channels": ["1001"], "owned_paths": ["/srv/ctl"], "can_borrow_mut": True},
        "proj-a": {"channels": ["2001"], "owned_paths": ["/srv/proj-a"]},
        "proj-b": {"channels": ["3001"], "owned_paths": ["/srv/proj-b"]},
    },
    "owner_only": {"protected_paths": ["/srv/prod-app"]},
}
SCENARIOS = {
    "read (allow, no audit)": ("2001", {"name": "view_file", "args": {"Path": "/srv/proj-a/a.py"}}),
    "write own (allow+audit)": ("2001", {"name": "write_file", "args": {"TargetFile": "/srv/proj-a/a.py"}}),
    "write cross (deny+audit)": ("3001", {"name": "write_file", "args": {"TargetFile": "/srv/proj-a/a.py"}}),
    "sudo (deny+audit)": ("2001", {"name": "run_command", "args": {"CommandLine": "sudo systemctl restart x"}}),
}


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    k = (len(xs) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def bench(argv: list[str], env: dict, payload: str, n: int) -> list[float]:
    out = []
    for _ in range(n):
        t = time.perf_counter()
        subprocess.run(argv, input=payload, capture_output=True, text=True, env=env, check=True)
        out.append((time.perf_counter() - t) * 1000)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=50)
    ap.add_argument("--bin", default=str(REPO / "rust" / "devbridge-guard" / "target" / "release" / "devbridge-guard"))
    ap.add_argument("--python", default="/usr/bin/python3" if Path("/usr/bin/python3").exists() else "python3")
    a = ap.parse_args()
    impls = {"python": [a.python, "-I", str(REPO / "devbridge" / "agy_hook.py")], "rust": [a.bin]}
    print(f"devbridge-guard size: {os.path.getsize(a.bin) / 1024:.0f} KiB ({a.bin})")
    print(f"{'scenario':26} {'impl':6} {'mean':>7} {'p50':>7} {'p95':>7}  (ms, n={a.n})")
    with tempfile.TemporaryDirectory(prefix="guard-bench-") as d:
        own = Path(d) / "ownership.json"
        own.write_text(json.dumps(OWN))
        for name, (ch, call) in SCENARIOS.items():
            payload = json.dumps({"toolCall": call})
            means = {}
            for impl, argv in impls.items():
                env = {"PATH": "/usr/bin:/bin", "HOME": d, "DEVBRIDGE_OWNERSHIP_FILE": str(own),
                       "DEVBRIDGE_STATE_DIR": str(Path(d) / f"state-{impl}"), "DEVBRIDGE_CHANNEL_ID": ch}
                bench(argv, env, payload, 3)  # warm-up (page cache)
                xs = bench(argv, env, payload, a.n)
                means[impl] = statistics.mean(xs)
                print(f"{name:26} {impl:6} {means[impl]:7.2f} {pct(xs, .5):7.2f} {pct(xs, .95):7.2f}")
            print(f"{'':26} speedup x{means['python'] / means['rust']:.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
