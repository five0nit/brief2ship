"""Measure real CLI intake and synthetic provider concurrency; no network."""

from __future__ import annotations

import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from brief2ship.discovery import PROVIDERS, discover
from brief2ship.discovery_models import Candidate, DiscoveryConfig, SourceReceipt


def provider(name):
    def fetch(query, limit, client):
        time.sleep(0.015)
        return [Candidate(name, "audit", "https://example.org/" + name)], SourceReceipt(
            name, "ok", limit, 1
        )

    return fetch


def main() -> None:
    cfg = DiscoveryConfig(
        sources=("github", "npm", "crates"), per_source=1, inspect_top=0
    )
    timings: dict[str, list[float]] = {
        name: [] for name in ("cli_start", "serial", "parallel", "cached")
    }
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch("brief2ship.discovery.enrich_osv", return_value=None),
        patch.dict(PROVIDERS, {s: provider(s) for s in cfg.sources}),
    ):
        root = Path(tmp)
        for i in range(12):
            t = time.perf_counter()
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "brief2ship",
                    "start",
                    "Follow up outstanding quotes",
                    "--project",
                    str(root / f"{i}.json"),
                ],
                check=True,
                env=env,
                stdout=subprocess.DEVNULL,
                cwd=root,
            )
            timings["cli_start"].append((time.perf_counter() - t) * 1000)
            baseline = None
            for name, n in [("serial", 1), ("parallel", 3), ("cached", 3)]:
                t = time.perf_counter()
                result = discover(
                    "audit",
                    cfg,
                    output_dir=root / f"{name}{i}",
                    workers=n,
                    observation_cache=None if n == 1 else root / f"cache{i}",
                )
                timings[name].append((time.perf_counter() - t) * 1000)
                if len(result.evaluated_candidates) != 3 or not all(
                    r.status == "ok" for r in result.sources
                ):
                    raise RuntimeError("fixture providers must all return results")
                if name == "cached" and not all(
                    any("reused local checkpoint" in w for w in r.warnings)
                    for r in result.sources
                ):
                    raise RuntimeError("expected cache hit for each source")
                ranked = (
                    result.evaluated_candidates,
                    result.decision_status,
                    result.selected_candidate_id,
                )
                if baseline is not None and baseline != ranked:
                    raise RuntimeError("serial/parallel decision mismatch")
                baseline = ranked
    print(
        json.dumps(
            {
                "scenario": "actual offline CLI start; discovery with three simulated 15 ms sources, no inspections or network",
                "runs": len(timings["serial"]),
                "parity": True,
                "milliseconds": {
                    name: {
                        "median": round(statistics.median(v), 2),
                        "p95": round(sorted(v)[math.ceil(len(v) * 0.95) - 1], 2),
                    }
                    for name, v in timings.items()
                },
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
