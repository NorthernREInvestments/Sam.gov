"""Deprecated entrypoint — prefer in-app ``m3.research.parallel_lanes``.

Kept so existing /data copies and ops muscle-memory still work: starts the
supervised in-process lanes (or blocks if already running in this interpreter).
For production durability, ``app.py`` boots ``start_parallel_lanes()``.
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("PAID_RESEARCH_ENABLED", "false")
os.environ.setdefault("OPENAI_ENABLED", "true")
os.environ.setdefault("M3_PARALLEL_LANES_ENABLED", "1")


def main() -> int:
    from m3.research.parallel_lanes import (
        parallel_lanes_status,
        start_parallel_lanes,
        stop_parallel_lanes,
    )

    started = start_parallel_lanes(force=True)
    print({"started": started, "status": parallel_lanes_status()}, flush=True)
    # If invoked as a standalone process, keep the interpreter alive so daemon
    # lane threads are not reaped when main returns.
    try:
        while True:
            st = parallel_lanes_status()
            print({"heartbeat": st}, flush=True)
            if not st.get("supervisor_alive"):
                print("supervisor_dead_restarting", flush=True)
                start_parallel_lanes(force=True)
            time.sleep(60)
    except KeyboardInterrupt:
        stop_parallel_lanes()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
