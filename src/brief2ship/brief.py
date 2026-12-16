"""Offline intake, routing and acceptance contracts. No model or network required."""

from __future__ import annotations

import json
import re
from pathlib import Path

SCHEMA = "brief2ship-project-v1"
MODES = ("quick", "standard", "comprehensive")
PACKS = {
    "script": {
        "sample": "Check a representative input, expected output and bad input."
    },
    "website": {
        "navigation": "Follow primary action and navigation using keyboard and touch; check links and accessible labels.",
        "brand": "Review typography, hierarchy, spacing, contrast, brand and meaningful imagery; remove filler.",
    },
    "application": {
        "onboarding": "Complete the primary journey from first use through save and reload.",
        "states": "Exercise empty, loading, invalid and failed states; recover without losing work.",
    },
    "dashboard": {
        "data": "Reconcile figures to the source, including missing and stale inputs.",
        "filters": "Exercise filters and reset; confirm chart labels, units and hierarchy support a decision.",
    },
    "automation": {
        "replay": "Replay the same input twice; check retries and absence of duplicate effects.",
        "recovery": "Exercise failure notification, logging, rollback and restart.",
    },
    "document": {
        "sources": "Reconcile figures and citations to the original sources.",
        "pages": "Review rendered pages for headings, tables, clipping and consistent layout.",
    },
    "general": {"journey": "Reproduce the main outcome from a fresh starting point."},
}
VISUAL = {"website", "application", "dashboard"}
MATCH = {
    "dashboard": r"dashboard|scorecard|analytics",
    "website": r"website|web site|landing page|homepage|portfolio|site",
    "application": r"app|application|portal|mobile app",
    "automation": r"automat\w*|integration|workflow|sync|scheduled|webhook",
    "script": r"script|cli|utility|command.line",
    "document": r"document|pdf|report|proposal|presentation|spreadsheet",
}
RISK = r"\b(production|payments?|checkout|billing|auth\w*|log[ -]?in|passwords?|pii|sensitive|personal data|medical|integrat\w*|webhooks?|delete|credentials?|public deploy\w*)\b"


def read_object(path: Path) -> dict:
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"expected a regular JSON file: {path}")
    with path.open("rb") as stream:
        raw = stream.read(10_000_001)
    if len(raw) > 10_000_000:
        raise ValueError("JSON input exceeds 10 MB")
    try:
        data = json.loads(raw.decode("utf8"))
    except RecursionError as exc:
        raise ValueError("JSON too deeply nested") from exc
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def clean(text: str) -> str:
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text) > 4000
        or "\x00" in text
    ):
        raise ValueError("expected non-empty text up to 4000 characters")
    return text.strip()


def checks(p: dict) -> dict[str, str]:
    result = {"outcome": clean(p["outcome"]), **PACKS[p["kind"]]}
    for group, prefix in [
        ("requirements", "need"),
        ("acceptance", "accept"),
        ("constraints", "constraint"),
    ]:
        if not isinstance(p[group], list):
            raise ValueError("expected list for " + group)
        for i, item in enumerate(p[group], 1):
            result[f"{prefix}{i}"] = clean(item)
    if p["kind"] in VISUAL:
        result.update(
            mobile="Inspect narrow phone screenshot: readable, no overlap, usable controls.",
            desktop="Inspect wide screenshot: deliberate layout, no clipping, clear primary action.",
        )
    if p["mode"] != "quick":
        result["edge"] = (
            "Test an alternate path and a realistic failure; check recovery."
        )
    if p["mode"] == "comprehensive":
        result.update(
            risk="Verify permissions, sensitive data boundaries and denied actions.",
            rollback="Demonstrate safe recovery, rollback and monitoring.",
        )
    return result


def risk(p: dict) -> bool:
    return bool(
        re.search(
            RISK,
            " ".join(
                [
                    p["request"],
                    p["outcome"],
                    *p["requirements"],
                    *p["acceptance"],
                    *p["constraints"],
                ]
            ),
            re.I,
        )
    )


def read_project(path: Path) -> dict:
    p = read_object(path)
    try:
        clean(p["request"])
        clean(p["design"])
        if not isinstance(p["scope"], dict):
            raise ValueError("invalid scope")
        plan = p["discovery_plan"]
        if (
            not isinstance(plan["sources"], list)
            or type(plan["inspect_top"]) is not int
        ):
            raise ValueError("invalid discovery plan")
        for item in plan["sources"]:
            clean(item)
        v = p["verification"]
        if not all(isinstance(v.get(k, {}), dict) for k in ("failed", "passed")):
            raise ValueError("invalid verification")
        solution = p["solution"]
        if solution:
            clean(solution["route"])
            clean(solution["next_step"])
            for tool in solution["components"]:
                clean(tool["name"])
                for need in tool["covers"]:
                    clean(need)
            for item in [*solution["missing"], *solution["skipped"]]:
                clean(item)
        if (
            p["schema"] == SCHEMA
            and p["mode"] in MODES
            and p["checks"] == checks(p)
            and (not risk(p) or p["mode"] == "comprehensive")
            and isinstance(p["verification"], dict)
            and isinstance(p["solution"], dict)
            and isinstance(p["history"], list)
            and type(p["attempts"]) is int
            and p["attempts"] >= 0
        ):
            return p
    except (KeyError, TypeError, AttributeError):
        pass
    raise ValueError(
        "invalid project or changed acceptance contract; start a fresh project"
    )


def intake(args) -> dict:
    text = clean(args.idea)
    pattern = read_project(args.pattern) if args.pattern else {}
    quote = bool(
        re.search(r"\b(quot(?:e|es|ations?)|estimates?)\b", text, re.I)
        and re.search(r"follow[ -]?up|outstanding|overdue", text, re.I)
    )
    detected = next(
        (k for k, v in MATCH.items() if re.search(r"\b(" + v + r")\b", text, re.I)),
        None,
    )
    kind = (
        args.kind
        or pattern.get("kind")
        or detected
        or ("dashboard" if quote else "general")
    )
    small = kind == "script" or re.search(
        r"\b(typo|rename|small fix|minor edit)\b", text, re.I
    )
    needs = list(dict.fromkeys(map(clean, args.need)))
    goals = (
        [
            "List outstanding quotes",
            "Show customer contact details",
            "Flag follow-ups due",
        ]
        if quote
        else []
    )
    design = (
        "Due-first mobile queue with one contact action per quote"
        if quote
        else (
            "Lead with the primary task; reuse existing brand and accessible controls"
            if kind in VISUAL
            else "Show the result first, with actionable failure and recovery guidance"
        )
    )
    outcome = (
        "Identify overdue quotes and the next customer contact in one view"
        if quote
        else text
    )
    p = dict(
        schema=SCHEMA,
        request=text,
        outcome=clean(args.outcome or outcome),
        kind=kind,
        audience=clean(args.audience or "Requester (assumed)"),
        design=clean(args.design or pattern.get("design") or design),
        requirements=needs or goals,
        constraints=list(map(clean, args.constraint)),
        acceptance=list(map(clean, args.accept)),
        references=list(map(clean, args.reference)),
        solution={},
        history=[],
        verification={},
        attempts=0,
        assumptions=[
            "Keep existing systems and avoid new subscriptions unless needed."
        ],
        question=None,
    )
    p["mode"] = (
        "comprehensive" if risk(p) else args.mode or ("quick" if small else "standard")
    )
    if (
        quote
        and not re.search(
            r"\b(in|from|using|via)\s+\S+|\b(crm|sheets|excel|csv)\b", text, re.I
        )
        and not args.reference
    ):
        p["question"] = "Where are your quotes currently stored?"
    elif kind == "general" and not needs and not args.outcome and not small:
        p["question"] = "What is the first task someone must be able to complete?"
    p["scope"] = {
        "essential": p["requirements"] or [p["outcome"]],
        "recommended": ["Draft a follow-up for review"]
        if quote
        else [next(iter(PACKS[kind].values()))],
        "optional": ["Conversion analytics"] if quote else [],
        "future": ["Automated scheduling"] if quote else [],
    }
    plan_checks(p)
    return p


def answer(p: dict, response: str) -> None:
    if not p.get("question"):
        raise ValueError("no open question")
    response = clean(response)
    if p["kind"] == "general":
        p["outcome"] = response
        p["scope"]["essential"] = [response]
    else:
        p["constraints"].append("Use the specified source: " + response)
    p.update(question=None, answer=response, solution={}, verification={})
    if risk(p):
        p["mode"] = "comprehensive"
    plan_checks(p)


def plan_checks(p: dict) -> None:
    kind = p["kind"]
    text = p["request"] + " " + p.get("answer", "")
    sources = ["local"]
    if p["mode"] != "quick":
        sources += ["github"]
        if kind in VISUAL or re.search(r"\b(node|javascript|typescript)\b", text, re.I):
            sources.append("npm")
        if kind == "automation" or re.search(r"\bpython\b", text, re.I):
            sources.append("pypi")
        if re.search(r"\brust\b", text, re.I):
            sources.append("crates")
    p["discovery_plan"] = dict(
        sources=sources,
        inspect_top={"quick": 1, "standard": 2, "comprehensive": 4}[p["mode"]],
    )
    p["checks"] = checks(p)
