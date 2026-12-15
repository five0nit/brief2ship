#!/usr/bin/env python3
"""Live retrieval gate for release verification; no candidate code or installs."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOPIC = "Python retry library with exponential backoff"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory for CLI receipts")
    parser.add_argument("--installed", action="store_true", help="Check this interpreter's installed package instead of src")
    output = parser.parse_args()
    root = output.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    environment = os.environ.copy()
    environment.pop("GITHUB_TOKEN", None)
    environment.pop("GH_TOKEN", None)
    environment.pop("PYTHONPATH", None)
    if not output.installed:
        environment["PYTHONPATH"] = str(ROOT / "src")
    with tempfile.TemporaryDirectory(prefix="brief2ship-live-") as temporary:
        environment["XDG_CACHE_HOME"] = temporary
        observed = None
        for name, query in (("exact", "tenacity"), ("cold", TOPIC), ("warm", TOPIC), ("resumed", TOPIC)):
            target = root / name
            command = [sys.executable, "-m", "brief2ship", "discover", query, "--sources", "pypi",
                       "--per-source", "3", "--limit", "3", "--inspect-top", "0", "--summary",
                       "--timeout", "20", "--total-timeout", "65", "--output", str(target)]
            if name in {"cold", "exact"}:
                command.append("--refresh-cache")
            if name == "resumed":
                command.extend(["--resume", str(root / "cold")])
            run = subprocess.run(command, cwd=temporary, env=environment, timeout=90, capture_output=True)
            if run.returncode != 5:
                raise RuntimeError(f"{name}: expected abstention for retrieval-only probe: {run!r}")
            receipt = json.loads((target / "discovery.json").read_bytes())
            source, = receipt["sources"]
            rows = receipt["evaluated_candidates"]
            names = [row["name"].lower() for row in rows if row["source"] == "pypi" and row["version"]]
            if (source["status"] != "ok" or source["error"] or not names
                    or receipt["discovery_status"] != "complete" or receipt["selected_candidate_id"]
                    or receipt["overall_recommendation"] != "inconclusive" or receipt["inspection_decisions"]):
                raise RuntimeError(f"{name}: incomplete or unsafe discovery; inspect {target}: {source}")
            if name == "exact" and ("tenacity" not in names or any("/simple/" in url for url in source["endpoints"])):
                raise RuntimeError(f"{name}: exact lookup depends on index or lost tenacity: {source}")
            if name != "exact" and not any(any(t in n for t in ("retry", "backoff", "tenacity")) for n in names):
                raise RuntimeError(f"{name}: no relevant topic result: {names}")
            stamp = receipt["config"]["source_observed_at"]["pypi"]
            if name == "cold":
                observed = stamp
            if name == "warm" and not any(w.startswith("PyPI name cache hit:") for w in source["warnings"]):
                raise RuntimeError("warm lookup did not use the name cache")
            if name == "resumed" and (observed != stamp or not any(
                w.startswith("reused local checkpoint observations from ") for w in source["warnings"]
            )):
                raise RuntimeError("successful checkpoint was not reused")
            print(json.dumps({"probe": name, "names": names, "observed_at": stamp, "receipt": str(target)}), flush=True)


if __name__ == "__main__":
    main()
