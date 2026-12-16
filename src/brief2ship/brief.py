"""Offline intake, routing and acceptance contracts. No model or network required."""

from __future__ import annotations

import json
import re
from pathlib import Path

SCHEMA = "brief2ship-project-v2"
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
RISK = r"\b(production|payments?|checkout|billing|auth|auth[zn]|authenticat\w*|authori[sz]\w*|oauth2?|sso|(?:log|sign)[\s-]?in|passwords?|pii|sensitive|personal data|medical|integrat\w*|webhooks?|delete|credentials?|public deploy\w*)\b"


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
        for i, item in enumerate(p[group], 1):
            result[f"{prefix}{i}"] = clean(item)
    if "source_answer" in p:
        result[f"constraint{len(p['constraints']) + 1}"] = clean(
            "Use the specified source: " + clean(p["source_answer"])
        )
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
    fields = [
        p["request"],
        p["outcome"],
        p["design"],
        clean(p["audience"]),
        p.get("source_answer", ""),
        *p["requirements"],
        *p["acceptance"],
        *p["constraints"],
    ]
    return any(re.search(RISK, field, re.IGNORECASE) for field in fields)


def read_project(path: Path) -> dict:
    p = read_object(path)
    try:
        clean(p["request"])
        clean(p["design"])
        if p.get("schema") != SCHEMA:
            raise ValueError(
                "outdated project; start a fresh project with --project PATH and reverify"
            )
        # Replay routing from declared inputs rather than trusting saved gates.
        expected = dict(p)
        derive(expected)
        if expected != p:
            raise ValueError("changed acceptance contract; start a fresh project")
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
            isinstance(p["verification"], dict)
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


def label(value: str) -> str:
    return " ".join(
        re.sub(r"(?<=[a-z])(?=[A-Z])", " ", clean(value))
        .casefold()
        .replace("_", " ")
        .split()
    )


def exclusions(constraints: list[str]) -> set[str]:
    """Only direct negative labels, not a general natural-language policy engine."""
    banned = set()
    for item in constraints:
        match = re.fullmatch(
            r"(?:do not|don't|never|must not|no|without) (.+)", label(item)
        )
        if match:
            banned.add(match[1].rstrip(".!"))
    return banned


TASK = "What is the first task someone must be able to complete?"
SOURCE = "Where are your quotes currently stored?"


def intake(args) -> dict:
    pattern = read_project(args.pattern) if args.pattern else {}
    p = dict(
        schema=SCHEMA,
        request=clean(args.idea),
        requested_kind=args.kind,
        pattern_kind=pattern.get("kind"),
        requested_mode=args.mode,
        requested_design=pattern.get("design")
        if args.design is None
        else clean(args.design),
        stated_outcome=None if args.outcome is None else clean(args.outcome),
        audience=clean(args.audience or "Requester (assumed)"),
        requirements=list(dict.fromkeys(map(clean, args.need))),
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
    )
    derive(p)
    return p


def derive(p: dict) -> None:
    """One routing path for start, clarification and saved-contract validation."""
    requested = p["requested_kind"]
    mode = p["requested_mode"]
    if (requested is not None and requested not in PACKS) or (
        mode is not None and mode not in MODES
    ):
        raise ValueError("invalid kind or mode")
    for group in ("references", "requirements", "constraints", "acceptance"):
        if not isinstance(p[group], list):
            raise ValueError("expected list for " + group)
    for ref in p["references"]:
        clean(ref)
    needs = p["requirements"]
    stated = p["stated_outcome"]
    outcome = clean(stated) if stated is not None else clean(p["request"])
    text = "\n".join([p["request"], outcome, *needs])
    quote = bool(
        re.search(r"\b(quot(?:e|es|ations?)|estimates?)\b", text, re.IGNORECASE)
        and re.search(r"follow[ -]?up|outstanding|overdue", text, re.IGNORECASE)
    )
    if "source_answer" in p and not quote:
        raise ValueError("unexpected quote source")
    detected = next(
        (
            k
            for k, v in MATCH.items()
            if re.search(r"\b(" + v + r")\b", text, re.IGNORECASE)
        ),
        None,
    )
    # The follow-up template is a suggestion, never a source of mandatory features.
    suggest = (
        quote
        and not (
            stated
            or needs
            or p["constraints"]
            or p["acceptance"]
            or requested
            or p["requested_design"]
        )
        and not re.search(
            r"\b(count|total|only|without|no|never|not)\b", text, re.IGNORECASE
        )
    )
    if detected in VISUAL and requested and requested not in VISUAL:
        raise ValueError(
            "visual task conflicts with --kind; clarify the brief before proceeding"
        )
    kind = (
        requested
        or detected
        or p["pattern_kind"]
        or ("dashboard" if suggest else "general")
    )
    small = kind == "script" or (
        kind == "general"
        and re.search(r"\b(typo|rename|small fix|minor edit)\b", text, re.IGNORECASE)
    )
    design = (
        "Lead with the primary task; reuse existing brand and accessible controls"
        if kind in VISUAL
        else "Show the result first, with actionable failure and recovery guidance"
    )
    p.update(
        kind=kind,
        outcome=outcome,
        design=design
        if p["requested_design"] is None
        else clean(p["requested_design"]),
    )
    p["mode"] = (
        "comprehensive" if risk(p) else mode or ("quick" if small else "standard")
    )
    essential = list(dict.fromkeys([*needs, outcome] if stated or not needs else needs))
    banned = exclusions(p["constraints"])
    if any(
        label(item).rstrip(".!") in banned for item in [*essential, *p["acceptance"]]
    ):
        raise ValueError(
            "requirement conflicts with a constraint; clarify before proceeding"
        )
    p["question"] = None
    if (
        quote
        and not p["references"]
        and not p.get("source_answer")
        and not re.search(
            r"\b(in|from|using|via)\s+\S+|\b(crm|sheets|excel|csv)\b",
            text,
            re.IGNORECASE,
        )
    ):
        p["question"] = SOURCE
    elif kind == "general" and not needs and not stated and not small and not quote:
        p["question"] = TASK
    p["scope"] = {
        "essential": essential,
        "recommended": [next(iter(PACKS[kind].values()))],
        "optional": ["List outstanding quotes", "Flag follow-ups due"]
        if suggest
        else [],
        "future": ["Automated scheduling"] if suggest else [],
    }
    plan_checks(p)


def answer(p: dict, response: str) -> None:
    response = clean(response)
    if p["question"] == TASK:
        p["stated_outcome"] = response
    elif p["question"] == SOURCE:
        p["source_answer"] = response
    else:
        raise ValueError("no open question")
    p.update(solution={}, verification={}, attempts=0)
    derive(p)


def plan_checks(p: dict) -> None:
    kind = p["kind"]
    text = " ".join(
        [p["request"], p["outcome"], *p["requirements"], p.get("source_answer", "")]
    )
    sources = ["local"]
    if p["mode"] != "quick":
        sources += ["github"]
        if kind in VISUAL or re.search(
            r"\b(node|javascript|typescript)\b", text, re.IGNORECASE
        ):
            sources.append("npm")
        if kind == "automation" or re.search(r"\bpython\b", text, re.IGNORECASE):
            sources.append("pypi")
        if re.search(r"\brust\b", text, re.IGNORECASE):
            sources.append("crates")
    p["discovery_plan"] = dict(
        sources=sources,
        inspect_top={"quick": 1, "standard": 2, "comprehensive": 4}[p["mode"]],
    )
    p["checks"] = checks(p)
