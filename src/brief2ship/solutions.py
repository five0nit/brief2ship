"""Compare user-supplied capabilities without executing software or calling APIs."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from .brief import clean, read_object

NATIVE = {
    "git": ["version control", "clone repository"],
    "ffmpeg": ["convert video", "extract audio"],
    "pandoc": ["convert document", "convert markdown"],
    "sqlite3": ["query sqlite", "export csv"],
    "curl": ["http request", "download file"],
    "zip": ["create zip"],
}


def label(value: str) -> str:
    return " ".join(
        re.sub(r"(?<=[a-z])(?=[A-Z])", " ", clean(value))
        .casefold()
        .replace("_", " ")
        .split()
    )


def api_options(path: Path):
    doc = read_object(path)
    if not str(doc.get("openapi", "")).startswith("3.") or not isinstance(
        doc.get("paths"), dict
    ):
        raise ValueError("expected OpenAPI 3 JSON with paths")
    for route, methods in doc["paths"].items():
        if not isinstance(methods, dict) or not route.startswith("/"):
            continue
        for method, op in methods.items():
            if method not in (
                "get",
                "post",
                "put",
                "patch",
                "delete",
                "head",
                "options",
                "trace",
            ) or not isinstance(op, dict):
                continue
            if op.get("deprecated"):
                continue
            names = [op[k] for k in ("summary", "operationId") if op.get(k)]
            if names:
                yield ("api", f"{path.name}: {method.upper()} {route}", names)


def reusable(path: Path):
    doc = read_object(path)
    key = doc.get("selected_candidate_id")
    if (
        doc.get("schema_version") != "brief2ship-discovery-v2"
        or not isinstance(key, str)
        or doc.get("decision_status") != "complete"
        or doc.get("discovery_status") != "complete"
        or doc.get("incomplete_reasons") != []
        or not doc.get("sources")
        or any(s.get("status") != "ok" or s.get("error") for s in doc["sources"])
    ):
        return None
    for c in doc.get("evaluated_candidates") or doc.get("candidates", []):
        insp = c.get("inspection") or {}
        if (
            c.get("canonical_id") != key
            or c.get("recommendation_status") != "ready"
            or c.get("hard_blockers") != []
            or c.get("required_checks") != []
            or c.get("license_review_required") is not False
            or insp.get("status") != "inspected"
            or c.get("recommendation")
            not in ("use-as-library", "fork", "selective-reuse")
            or doc.get("overall_recommendation") != c["recommendation"]
        ):
            continue
        if key.startswith("local:"):
            pin = insp.get("snapshot_sha256")
            if (
                not pin
                or not re.fullmatch("[a-f0-9]{64}", pin)
                or not key.endswith(":sha256:" + pin)
            ):
                continue
        elif key.startswith("repo:"):
            pin = insp.get("commit")
            if (
                not pin
                or not re.fullmatch("[a-f0-9]{40,64}", pin)
                or not key.endswith("@" + pin)
            ):
                continue
        elif (
            not c.get("version")
            or not key.endswith("@" + c["version"])
            or c["version"] in ("unknown", "observed")
        ):
            continue
        return ("component", key, [clean(doc["query"])])
    return None


def solve(p: dict, args) -> dict:
    needs = p["requirements"] or [p["outcome"]]
    options = []
    skipped = []
    for spec in args.owned:
        name, _, values = spec.partition("=")
        options.append(("owned", clean(name), [clean(x) for x in values.split(",")]))
    if args.native:
        options.extend(
            ("native", name, values)
            for name, values in NATIVE.items()
            if shutil.which(name)
        )
    try:
        for api in args.api:
            options.extend(api_options(api))
        for receipt in args.receipt:
            item = reusable(receipt)
            if item:
                options.append(item)
            else:
                skipped.append(receipt.name + ": no complete, pinned, ready selection")
    except (TypeError, AttributeError, KeyError) as exc:
        raise ValueError("malformed capability input") from exc
    if len(options) > 2000:
        raise ValueError("limit inputs to 2000 options")
    available = []
    for kind, name, values in options:
        labels = {label(v) for v in values}
        covered = [n for n in needs if label(n) in labels]
        if covered:
            available.append(dict(kind=kind, name=name, covers=covered))
    missing = list(needs)
    selected = []
    # Prefer one existing configuration over custom assembly; stable ties by input order.
    while missing and available:
        best = max(
            available, key=lambda opt: len(set(opt["covers"]).intersection(missing))
        )
        rest = [n for n in missing if n not in best["covers"]]
        if rest == missing:
            break
        selected.append(best)
        available.remove(best)
        missing = rest
    if missing:
        route = "investigate"
    elif len(selected) > 1:
        route = "combine"
    elif selected[0]["kind"] in ("owned", "native"):
        route = "no-build"
    else:
        route = "integrate"
    return dict(
        route=route,
        components=selected,
        missing=missing,
        alternatives=available,
        skipped=skipped,
        next_step={
            "investigate": "Search unmet needs; no clean build inferred.",
            "no-build": "Test the existing configuration against a real example before building.",
            "combine": "Map data formats, permissions and failure handling across components; test the handoff.",
            "integrate": "Check version, access, cost and compatibility; exercise a minimal integration.",
        }[route],
        basis="Exact capability labels only. Advisory, not proof of compatibility or permission.",
    )
