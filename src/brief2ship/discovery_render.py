"""Deterministic JSON and inert Markdown discovery receipts."""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path

from .discovery_models import Candidate, DiscoveryResult
from .render import atomic_write

_UNSAFE_CONTROLS = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)


def _safe(value: object) -> str:
    return _UNSAFE_CONTROLS.sub("", str(value)).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _code(value: object) -> str:
    text = _safe(value)
    runs = [len(match.group(0)) for match in re.finditer(r"`+", text)]
    fence = "`" * (max(runs, default=0) + 1)
    return f"{fence} {text} {fence}" if text.startswith(("`", " ")) or text.endswith(("`", " ")) else f"{fence}{text}{fence}"


def render_discovery_json(result: DiscoveryResult) -> str:
    return json.dumps(result.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _all_candidates(result: DiscoveryResult) -> list[Candidate]:
    return result.evaluated_candidates or result.candidates


def summary_payload(result: DiscoveryResult, output_dir: Path) -> dict:
    """Shared handoff contract for human and machine output."""
    evaluated = _all_candidates(result)
    selected = next((item for item in evaluated if item.canonical_id == result.selected_candidate_id), None) if result.selected_candidate_id else None
    top = selected or (result.candidates[0] if result.candidates else None)
    score = top.score if top else None
    payload = {
        "schema_version": result.schema_version,
        "decision": result.overall_recommendation,
        "decision_status": result.decision_status,
        "discovery_status": result.discovery_status,
        "selected_candidate": _safe(selected.name) if selected else None,
        "selected_candidate_id": result.selected_candidate_id,
        "selected_version": selected.version if selected else None,
        "selected_commit": selected.inspection.commit if selected and selected.inspection else None,
        "source_observed_at": result.config.get("source_observed_at", {}),
        "top_candidate": _safe(top.name) if top else None,
        "top_candidate_status": top.recommendation_status if top else None,
        "top_snapshot_sha256": top.inspection.snapshot_sha256 if top and top.inspection else None,
        "top_worktree_dirty": top.inspection.worktree_dirty if top and top.inspection else None,
        "score": score.total if score else None,
        "decision_score": score.decision_score if score else None,
        "coverage": score.coverage if score else None,
        "evaluated_count": len(evaluated),
        "displayed_count": len(result.candidates),
        "hard_blocker_count": sum(len(item.hard_blockers) for item in evaluated),
        "required_checks": [_safe(value) for value in top.required_checks] if top else [],
        "requirement_checks": [asdict(value) for value in getattr(top, "requirement_checks", [])] if top else [],
        "incomplete_reasons": [_safe(value) for value in result.incomplete_reasons],
        "sources": [{
            "source": item.source, "status": item.status, "returned": item.returned,
            "error": _safe(item.error) if item.error else None,
            "warning_count": len(item.warnings),
        } for item in result.sources],
        "receipts": {kind: str(output_dir / f"discovery.{extension}") for kind, extension in (("markdown", "md"), ("json", "json"))},
    }
    size_limited = any(
        item.source == "pypi" and "cap" in (item.error or "").lower() and "byte" in (item.error or "").lower()
        for item in result.sources
    )
    if size_limited:
        next_action = "PyPI size limit reached. Try an exact package name or review the index limit; retry alone cannot fix it."
    elif result.discovery_status != "complete":
        next_action = "Retry failed sources with --resume and the same query/source scope; review checkpoint freshness."
    elif result.decision_status == "inconclusive" and top and top.recommendation_status == "review-required":
        next_action = "Review the complete license including surrounding text; neither reuse nor build-clean is authorized."
    elif result.decision_status == "inconclusive":
        next_action = "Review missing evidence, refine the query or increase --inspect-top; no build decision is authorized."
    elif result.decision_status == "provisional":
        next_action = "Validate the selected candidate's required checks before implementation."
    elif result.overall_recommendation == "build-clean":
        next_action = "Review the bounded negative evidence and record the clean-build rationale."
    else:
        next_action = "Use the pinned candidate and retain this receipt with implementation verification."
    payload["next_action"] = next_action
    return payload


def render_discovery_summary(result: DiscoveryResult, output_dir: Path) -> str:
    """Compact JSON for operators; full receipts remain authoritative."""
    payload = summary_payload(result, output_dir)
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def render_discovery_text(result: DiscoveryResult, output_dir: Path) -> str:
    payload = summary_payload(result, output_dir)
    lines = [
        f"Decision: {payload['decision']} ({payload['decision_status']})",
        f"Discovery: {payload['discovery_status']}; {payload['evaluated_count']} candidates evaluated",
        f"Selected: {payload['selected_candidate'] or 'none'}",
    ]
    if payload["selected_candidate_id"]:
        lines.append(f"Identity: {_safe(payload['selected_candidate_id'])}")
    for label, key in (("Version", "selected_version"), ("Commit", "selected_commit")):
        if payload[key]:
            lines.append(f"{label}: {_safe(payload[key])}")
    if payload["top_snapshot_sha256"]:
        lines.append(f"Top inspected snapshot (SHA-256): {payload['top_snapshot_sha256']}")
        dirty = payload["top_worktree_dirty"]
        lines.append(f"Top worktree dirty: {dirty if dirty is not None else 'unknown'}")
    for source, observed_at in sorted(payload["source_observed_at"].items()):
        lines.append(f"Observed {_safe(source)}: {_safe(observed_at)}")
    for check in payload["required_checks"]:
        lines.append(f"Required check: {check}")
    for check in payload["requirement_checks"]:
        lines.append(f"Requirement: {_safe(check['requirement'])} ({_safe(check['status'])})")
        for evidence in check["evidence"]:
            lines.append(f"  Evidence: {_safe(evidence)}")
    for reason in payload["incomplete_reasons"]:
        lines.append(f"Incomplete: {reason}")
    lines.extend([f"Next: {payload['next_action']}", f"Receipt: {payload['receipts']['markdown']}"])
    return "\n".join(lines) + "\n"


def _score(candidate: Candidate, key: str) -> str:
    if not candidate.score:
        return "0.00"
    return f"{candidate.score.components.get(key, 0):.2f}"


def _observed_number(value: int | None) -> str:
    return str(value) if value is not None else "unknown"


def _issue_evidence(candidate: Candidate) -> str:
    if candidate.open_issues is None:
        return "unknown"
    suffix = "issue-only" if candidate.open_issues_exact else "issues+pull-requests"
    return f"{candidate.open_issues} ({suffix})"


def render_discovery_markdown(result: DiscoveryResult) -> str:
    lines = [
        "# Brief2Ship code-discovery receipt",
        "",
        "## Decision",
        "",
        f"- Overall: {_code(result.overall_recommendation)}",
        f"- Decision status: {_code(result.decision_status)}",
        f"- Discovery status: {_code(result.discovery_status)}",
        f"- Selected candidate: {_code(result.selected_candidate_id or 'none; shortlist entries are leads')}",
        f"- Reason: {_code(result.recommendation_reason)}",
        f"- Query: {_code(result.query)}",
        f"- Started: {_code(result.started_at)}",
        f"- Completed: {_code(result.completed_at)}",
        f"- Displayed / evaluated candidates: {len(result.candidates)} / {len(_all_candidates(result))}",
        f"- Core query: {_code(result.query_plan.get('core_query', result.query))}",
        f"- Requested constraints: {_code('; '.join(result.query_plan.get('constraints', [])) or 'none extracted')}",
        f"- Incomplete evidence: {_code('; '.join(result.incomplete_reasons) or 'none')}",
        "",
        "## Ranked candidates",
        "",
        "| # | Score | Decision score | Coverage | Candidate | Source | Feature | Activity | Dependencies | Security | Tests | Portability | Reuse | Adoption | Recommendation | Status |",
        "|---:|---:|---:|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for index, candidate in enumerate(result.candidates, 1):
        lines.append(
            "| "
            + " | ".join(
                [
                    str(index),
                    f"{candidate.score.total if candidate.score else 0:.2f}",
                    f"{candidate.score.decision_score if candidate.score else 0:.2f}",
                    f"{candidate.score.coverage if candidate.score else 0:.2f}",
                    _code(candidate.name),
                    _code(candidate.source),
                    _score(candidate, "feature_match"),
                    _score(candidate, "maintenance_activity"),
                    _score(candidate, "dependency_weight"),
                    _score(candidate, "security_posture"),
                    _score(candidate, "test_quality"),
                    _score(candidate, "portability"),
                    _score(candidate, "reuse_readiness"),
                    _score(candidate, "adoption_health"),
                    _code(candidate.recommendation),
                    _code(candidate.recommendation_status),
                ]
            )
            + " |"
        )
    lines.extend(["", "## Inspection allocation", ""])
    for allocation in result.inspection_decisions:
        lines.append(f"- {_code(allocation['candidate'])}: {_code(allocation['reason'])}; status={_code(allocation['status'])}")
    if not result.inspection_decisions:
        lines.append("No inspection slots used; candidates remain unverified leads.")
    lines.extend(["", "## Candidate evidence", ""])
    for index, candidate in enumerate(_all_candidates(result), 1):
        lines.extend(
            [
                f"### {index}. {_code(candidate.name)}",
                "",
                f"- URL: {_code(candidate.url)}",
                f"- Repository: {_code(candidate.repository_url or 'unknown')}",
                f"- Local path: {_code(candidate.local_path or 'not local')}",
                f"- Homepage/demo: {_code(candidate.homepage or 'unknown')}",
                f"- Version: {_code(candidate.version or 'unknown')}",
                f"- Canonical identity: {_code(candidate.canonical_id or 'unknown')}",
                f"- License: {_code(candidate.license or 'unknown')}",
                f"- Normalized license: {_code(candidate.normalized_license or 'unknown')}",
                f"- Requested constraint checks: {_code('; '.join(candidate.constraint_checks) or 'none')}",
                f"- Requirement evidence: {_code(json.dumps([asdict(value) for value in candidate.requirement_checks], ensure_ascii=False))}",
                f"- Retrieval evidence: {_code(json.dumps(candidate.retrieval_evidence, ensure_ascii=False))}",
                f"- Activity: {_code(candidate.updated_at or candidate.published_at or 'unknown')}",
                f"- Dependencies: {_code(candidate.dependency_count if candidate.dependency_count is not None else 'unknown')}",
                f"- Stars / forks / watchers: {_code(' / '.join((_observed_number(candidate.stars), _observed_number(candidate.forks), _observed_number(candidate.watchers))))}",
                f"- Contributors / open issues: {_code(' / '.join((_observed_number(candidate.contributors), _issue_evidence(candidate))))}",
                f"- Vulnerabilities: {_code(', '.join(candidate.vulnerabilities) if candidate.vulnerabilities else 'none observed' if candidate.vulnerabilities_checked else 'unknown')}",
                f"- Recommendation: {_code(candidate.recommendation)}",
                f"- Recommendation status: {_code(candidate.recommendation_status)}",
                f"- Hard blockers: {_code('; '.join(candidate.hard_blockers) or 'none')}",
                f"- Required checks: {_code('; '.join(candidate.required_checks) or 'none')}",
            ]
        )
        if candidate.inspection:
            lines.extend(
                [
                    f"- Inspection: {_code(candidate.inspection.status)}",
                    f"- Clone: {_code(candidate.inspection.clone_path or 'not cloned')}",
                    f"- Commit: {_code(candidate.inspection.commit or 'unknown')}",
                    f"- Inspected snapshot SHA-256: {_code(candidate.inspection.snapshot_sha256 or 'unavailable')}",
                    f"- Worktree dirty: {_code(candidate.inspection.worktree_dirty if candidate.inspection.worktree_dirty is not None else 'unknown')}",
                    f"- Manifests: {_code(', '.join(candidate.inspection.manifest_files) or 'none')}",
                    f"- Test files: `{len(candidate.inspection.test_files)}`",
                    f"- CI files: `{len(candidate.inspection.ci_files)}`",
                ]
            )
            if candidate.inspection.test_receipt:
                lines.extend(
                    [
                        f"- Sandboxed tests: {_code(candidate.inspection.test_receipt.status)}",
                        f"- Sandbox: {_code(candidate.inspection.test_receipt.sandbox)}",
                        f"- Exit: {_code(candidate.inspection.test_receipt.exit_code)}",
                    ]
                )
        if candidate.score:
            lines.extend(["", "Score evidence:", ""])
            for component, evidence in candidate.score.evidence.items():
                lines.append(f"- {_code(component)}: {_code('; '.join(evidence))}")
        lines.append("")
    lines.extend(["## Source receipts", ""])
    for source in result.sources:
        lines.append(
            f"- {_code(source.source)}: status={_code(source.status)}, returned={_code(source.returned)}, rate-limit-remaining={_code(source.rate_limit_remaining)}"
        )
        if source.error:
            lines.append(f"  - Error: {_code(source.error)}")
        if source.queries:
            lines.append(f"  - Queries: {_code('; '.join(source.queries))}")
        for warning in source.warnings:
            lines.append(f"  - Warning: {_code(warning)}")
    lines.extend(["", "## Limitations", ""])
    lines.extend(f"- {_code(value)}" for value in result.limitations)
    return "\n".join(lines).rstrip() + "\n"


def write_discovery(result: DiscoveryResult, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    atomic_write(output_dir / "discovery.json", render_discovery_json(result))
    receipt = atomic_write(output_dir / "discovery.md", render_discovery_markdown(result))
    candidates_dir = output_dir / "candidates"
    candidates_dir.mkdir(exist_ok=True)
    for index, candidate in enumerate(_all_candidates(result), 1):
        filename = re.sub(r"[^A-Za-z0-9_.-]+", "-", candidate.name).strip("-.")[:80] or "candidate"
        atomic_write(
            candidates_dir / f"{index:02d}-{filename}.json",
            json.dumps(candidate.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )
    return receipt
