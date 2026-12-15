"""Explainable deterministic scoring for code and package candidates."""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone

from .discovery_licenses import is_permissive_license, normalize_license, license_body_match
from .discovery_models import Candidate, RequirementCheck, ScoreBreakdown
from .discovery_query import plan_query

_COMPONENT_MAX = {
    "feature_match": 25.0,
    "maintenance_activity": 15.0,
    "dependency_weight": 10.0,
    "security_posture": 15.0,
    "test_quality": 10.0,
    "portability": 10.0,
    "reuse_readiness": 10.0,
    "adoption_health": 5.0,
}
_UNKNOWN_PENALTY = {
    "feature_match": 0.15,
    "maintenance_activity": 0.15,
    "dependency_weight": 0.10,
    "security_posture": 0.30,
    "test_quality": 0.20,
    "portability": 0.15,
    "reuse_readiness": 0.15,
    "adoption_health": 0.05,
}
_STOPWORDS = {"a", "an", "and", "for", "of", "or", "the", "to", "with"}
_REUSE_RECOMMENDATIONS = frozenset({"use-as-library", "fork", "selective-reuse"})
_FEATURE_RELEVANCE_THRESHOLD = 8.0
_SOURCE_RANK_CAP = 20


def tokenize(value: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+", value.lower().replace("_", "-").replace(".", "-"))
        if len(token) > 1 and token not in _STOPWORDS
    }


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _feature_score(query: str, candidate: Candidate) -> tuple[float, list[str]]:
    query_tokens = tokenize(query)
    name_tokens = tokenize(candidate.name)
    description_tokens = tokenize(candidate.description)
    topic_tokens = tokenize(" ".join(candidate.topics))
    inspection_tokens = tokenize(
        " ".join(
            (candidate.inspection.manifest_files + candidate.inspection.feature_terms)
            if candidate.inspection
            else []
        )
    )
    if not query_tokens:
        return 0.0, ["query had no scoreable tokens"]
    name_overlap = len(query_tokens & name_tokens) / len(query_tokens)
    description_overlap = len(query_tokens & description_tokens) / len(query_tokens)
    topic_overlap = len(query_tokens & topic_tokens) / len(query_tokens)
    inspection_overlap = len(query_tokens & inspection_tokens) / len(query_tokens)
    phrase_bonus = 3.0 if query.lower() in f"{candidate.name} {candidate.description}".lower() else 0.0
    identity_tokens = tokenize(candidate.name.rsplit("/", 1)[-1])
    identity_bonus = (
        4.0
        if identity_tokens
        and identity_tokens <= query_tokens
        and sum(len(token) for token in identity_tokens) >= 6
        else 0.0
    )
    score = min(
        25.0,
        10 * name_overlap
        + 8 * description_overlap
        + 4 * topic_overlap
        + 3 * inspection_overlap
        + phrase_bonus
        + identity_bonus,
    )
    return score, [
        f"core relevance query={query}",
        f"name token coverage={name_overlap:.2f}",
        f"description token coverage={description_overlap:.2f}",
        f"topic token coverage={topic_overlap:.2f}",
        f"exact phrase bonus={phrase_bonus:.0f}",
        f"candidate identity bonus={identity_bonus:.0f}",
    ]


_PLATFORMS = {"android", "ios", "linux", "macos", "windows"}
_RUNTIMES = {
    ".net", "c#", "c++", "deno", "go", "java", "javascript", "kotlin",
    "node", "php", "python", "ruby", "rust", "swift", "typescript",
}
_REQUIREMENT_ALIASES = {"golang": "go", "node.js": "node"}


def _requirement_signals(candidate: Candidate) -> list[tuple[str, str]]:
    """Read explicit declarations; mere language/platform mentions prove nothing.

    Repository README evidence is deliberately excluded for registry candidates:
    a shared repository is not proof that a particular package supports a target.
    """
    signals = [
        (value.strip().lower().replace(" ", "-"), f"{field_name}: {value}")
        for field_name in ("portability_signals", "reuse_signals", "topics")
        for value in getattr(candidate, field_name)
    ]
    # Only a leading artifact declaration counts. "Android launcher with
    # Windows-only examples" and "not Windows-only" do not restrict the artifact.
    for match in re.finditer(r"(?i)^\s*(?:an?\s+)?([a-z.+#]+)[ -]only\b", candidate.description):
        target = _REQUIREMENT_ALIASES.get(match.group(1).lower(), match.group(1).lower())
        if target in _PLATFORMS | _RUNTIMES:
            signals.append((f"{target}-only", f"description declaration: {match.group(0)}"))
    return signals


def _check_requirement(candidate: Candidate, requirement: str) -> RequirementCheck:
    normalized = requirement.lower().strip()
    target = _REQUIREMENT_ALIASES.get(normalized, normalized)
    signals = _requirement_signals(candidate)
    positive: list[str] = []
    negative: list[str] = []
    family = _PLATFORMS if target in _PLATFORMS else _RUNTIMES if target in _RUNTIMES else set()
    if family:
        for signal, evidence in signals:
            if signal in {f"{target}-only", f"supports-{target}", f"{target}-supported"}:
                positive.append(evidence)
            if signal in {f"no-{target}", f"unsupported-{target}", f"{target}-unsupported"}:
                negative.append(evidence)
            exclusive = signal.removesuffix("-only") if signal.endswith("-only") else ""
            exclusive = _REQUIREMENT_ALIASES.get(exclusive, exclusive)
            if exclusive in family and exclusive != target:
                negative.append(evidence)
        inspection = candidate.inspection
        if (target == "python" and candidate.source == "local" and inspection
                and inspection.status == "inspected" and inspection.snapshot_sha256 and inspection.root_requires_python):
            positive.append(f"root pyproject.toml declares requires-python: {inspection.root_requires_python}; "
                            "version compatibility unverified")
        ecosystem_runtime = {"pypi": "python", "npm": "javascript", "crates": "rust"}
        if ecosystem_runtime.get(candidate.source) == target:
            positive.append(f"package ecosystem: {candidate.source} ({target}); version compatibility unverified")
    else:
        # Version ranges and compound requirements stay unknown. A matching
        # language or a host test pass cannot establish their compatibility.
        resource_signals = {
            "offline": ({"offline", "offline-capable"}, {"network-required", "internet-required", "cloud-required"}),
            "no network": ({"offline", "offline-capable"}, {"network-required", "internet-required", "cloud-required"}),
            "no internet": ({"offline", "offline-capable"}, {"network-required", "internet-required", "cloud-required"}),
            "no-cloud": ({"no-cloud", "cloud-free", "offline"}, {"cloud-required"}),
            "cloud-free": ({"no-cloud", "cloud-free", "offline"}, {"cloud-required"}),
        }
        normalized_resource = re.sub(r"^(?:without|no) cloud(?: services?)?$", "no-cloud", normalized)
        normalized_resource = re.sub(r"^without (network|internet)(?: access)?$", r"no \1", normalized_resource)
        if normalized_resource in resource_signals:
            supported, unsupported = resource_signals[normalized_resource]
            for signal, evidence in signals:
                if signal in supported:
                    positive.append(evidence)
                if signal in unsupported:
                    negative.append(evidence)
        if normalized in {"dependency-free", "zero-dependency", "no-dependency", "no dependencies", "without dependencies"}:
            if candidate.dependency_count is not None and candidate.dependency_count > 0:
                negative.append(f"declared dependency count: {candidate.dependency_count}")
            elif candidate.dependency_count == 0:
                return RequirementCheck(requirement, "unknown", [
                    "declared dependency count: 0; optional, system and dynamic dependencies unverified"
                ])
    if positive and negative:
        return RequirementCheck(requirement, "unknown", ["conflicting declarations require review", *positive, *negative])
    if negative:
        return RequirementCheck(requirement, "fail", negative)
    if positive:
        return RequirementCheck(requirement, "pass", positive)
    return RequirementCheck(requirement, "unknown", ["no scoped declaration verifies this requirement"])


def _record_constraint_checks(candidate: Candidate, constraints: tuple[str, ...]) -> None:
    candidate.requirement_checks = [
        _check_requirement(candidate, constraint)
        for constraint in dict.fromkeys(constraints)
    ]
    candidate.constraint_checks = [
        f"requested constraint {'unverified' if check.status == 'unknown' else check.status}: "
        f"{check.requirement}; {'; '.join(check.evidence)}"
        for check in candidate.requirement_checks
    ]


def _maintenance_score(candidate: Candidate, now: datetime) -> tuple[float, list[str]]:
    if candidate.archived:
        return 0.0, ["repository is archived"]
    if candidate.deprecated or candidate.disabled:
        return 0.0, ["candidate is deprecated, yanked, or disabled"]
    observed = _parse_date(candidate.updated_at) or _parse_date(candidate.published_at)
    if observed is None:
        return 6.0, ["activity date unknown; neutral score"]
    days = max(0, (now - observed).days)
    if days <= 30:
        score = 15.0
    elif days <= 90:
        score = 13.0
    elif days <= 180:
        score = 11.0
    elif days <= 365:
        score = 8.0
    elif days <= 730:
        score = 5.0
    else:
        score = 2.0
    return score, [f"last activity {days} days ago"]


def _dependency_score(candidate: Candidate) -> tuple[float, list[str]]:
    count = candidate.dependency_count
    if count is None and candidate.inspection and candidate.source in {"github", "local"}:
        count = candidate.inspection.dependency_count
    if count is None:
        return 5.0, ["dependency count unknown; neutral score"]
    if count == 0:
        score = 10.0
    elif count <= 5:
        score = 9.0
    elif count <= 15:
        score = 7.0
    elif count <= 30:
        score = 5.0
    elif count <= 75:
        score = 3.0
    else:
        score = 1.0
    return score, [f"declared dependencies={count}"]


def _security_score(candidate: Candidate) -> tuple[float, list[str]]:
    evidence: list[str] = []
    if candidate.vulnerabilities_checked:
        vulnerability_points = max(0.0, 8.0 - min(8.0, len(candidate.vulnerabilities) * 4.0))
        evidence.append(f"OSV findings={len(candidate.vulnerabilities)}")
    else:
        vulnerability_points = 3.0
        evidence.append("OSV status unknown; partial neutral score")
    if is_permissive_license(candidate.normalized_license):
        license_points = 4.0
        evidence.append(f"permissive license={candidate.normalized_license}")
    elif candidate.license:
        license_points = 2.0
        evidence.append(f"license requires review={candidate.license}")
    else:
        license_points = 0.0
        evidence.append("license missing")
    if candidate.security_policy is True:
        policy_points = 3.0
        evidence.append("security policy present")
    elif candidate.security_policy is False:
        policy_points = 0.0
        evidence.append("security policy absent")
    else:
        policy_points = 1.0
        evidence.append("security policy unknown")
    if candidate.archived:
        return 0.0, evidence + ["archived override"]
    return min(15.0, vulnerability_points + license_points + policy_points), evidence


def _test_score(candidate: Candidate) -> tuple[float, list[str]]:
    signals = set(candidate.test_signals)
    inspection = candidate.inspection
    score = 0.0
    evidence: list[str] = []
    if signals or (inspection and inspection.test_files):
        score += 4.0
        evidence.append("test files/signals present")
    if inspection and inspection.ci_files:
        score += 3.0
        evidence.append("CI workflow present")
    if inspection and inspection.test_command:
        score += 2.0
        evidence.append("test command detected")
    if inspection and inspection.test_receipt:
        if inspection.test_receipt.status == "passed":
            score += 1.0
            evidence.append("sandboxed tests passed")
        elif inspection.test_receipt.status == "failed":
            score = max(0.0, score - 2.0)
            evidence.append("sandboxed tests failed")
    if not evidence:
        return 3.0, ["test evidence unknown; partial neutral score"]
    return min(10.0, score), evidence


def _portability_score(candidate: Candidate) -> tuple[float, list[str]]:
    signals = {signal.lower() for signal in candidate.portability_signals}
    score = 6.0
    evidence = ["cross-platform status not disproven; neutral baseline"]
    if candidate.language and candidate.language.lower() in {"python", "javascript", "typescript", "rust", "go", "java"}:
        score += 2.0
        evidence.append(f"portable ecosystem={candidate.language}")
    if any("cross-platform" in signal or "os-independent" in signal for signal in signals):
        score += 2.0
        evidence.append("explicit cross-platform signal")
    if any("windows-only" in signal or "linux-only" in signal or "macos-only" in signal for signal in signals):
        score = min(score, 3.0)
        evidence.append("platform restriction detected")
    return min(10.0, score), evidence


def _reuse_score(candidate: Candidate) -> tuple[float, list[str]]:
    signals = {signal.lower() for signal in candidate.reuse_signals}
    inspection = candidate.inspection
    score = 2.0 if candidate.repository_url else 1.0
    evidence = ["repository link present" if candidate.repository_url else "repository link missing"]
    if candidate.description:
        score += 1.0
        evidence.append("description present")
    if is_permissive_license(candidate.normalized_license):
        score += 1.0
        evidence.append(f"normalized permissive license={candidate.normalized_license}")
    if inspection:
        if inspection.docs_files:
            score += 2.0
            evidence.append("documentation present")
        if inspection.example_files:
            score += 1.0
            evidence.append("examples present")
        if inspection.manifest_files:
            score += 2.0
            evidence.append("package/build manifest present")
        if 0 < inspection.source_file_count <= 2_000:
            score += 1.0
            evidence.append("bounded source footprint")
    elif signals:
        score += min(3.0, float(len(signals)))
        evidence.append(f"registry reuse signals={len(signals)}")
    return min(10.0, score), evidence


def _adoption_score(candidate: Candidate) -> tuple[float, list[str]]:
    values = [
        value
        for value in (candidate.stars, candidate.downloads)
        if value is not None and value >= 0
    ]
    if not values:
        score = 1.5
        evidence = ["adoption data unknown; partial neutral score"]
    else:
        strongest = max(values)
        score = min(3.5, math.log10(strongest + 1) * 1.25)
        evidence = [f"strongest adoption signal={strongest}"]

    if candidate.forks is not None:
        score += min(0.75, math.log10(candidate.forks + 1) * 0.3)
        evidence.append(f"forks={candidate.forks}")
    if candidate.watchers is not None:
        score += min(0.5, math.log10(candidate.watchers + 1) * 0.25)
        evidence.append(f"watchers={candidate.watchers}")
    if candidate.contributors is not None:
        score += min(0.75, math.log10(candidate.contributors + 1) * 0.5)
        evidence.append(f"contributors={candidate.contributors}")

    if candidate.open_issues is not None:
        if candidate.open_issues_exact:
            issue_penalty = 0.0
            if candidate.stars is not None:
                ratio = candidate.open_issues / max(1, candidate.stars)
                if candidate.open_issues >= 50 and ratio >= 0.5:
                    issue_penalty = 1.5
                elif candidate.open_issues >= 20 and ratio >= 0.25:
                    issue_penalty = 0.75
            elif candidate.open_issues >= 100:
                issue_penalty = 0.75
            if issue_penalty:
                score -= issue_penalty
                evidence.append(
                    f"issue health penalty={issue_penalty:.2f}; open issues={candidate.open_issues}"
                )
            else:
                evidence.append(f"open issues={candidate.open_issues}")
        else:
            evidence.append(
                f"issues and pull requests combined={candidate.open_issues}; no issue penalty"
            )
    return min(5.0, max(0.0, score)), evidence


def recommend(candidate: Candidate) -> str:
    if candidate.score is None:
        return "unscored"
    total = candidate.score.total
    feature = candidate.score.components["feature_match"]
    security = candidate.score.components["security_posture"]
    license_missing = not bool((candidate.license or "").strip())
    license_incompatible = not license_missing and not is_permissive_license(
        candidate.normalized_license
    )
    receipt = candidate.inspection.test_receipt if candidate.inspection else None
    if any(check.status == "fail" for check in candidate.requirement_checks):
        return "reject"
    if receipt and receipt.status in {"failed", "timeout", "oom", "signaled", "zero_tests"}:
        return "reject"
    if candidate.archived:
        return "reject"
    if candidate.deprecated or candidate.gated or candidate.disabled:
        return "reject"
    if candidate.vulnerabilities:
        return "reject"
    if candidate.license_review_required:
        return "inconclusive"
    if license_missing or license_incompatible or security < 6:
        return "reject"
    if total < 45:
        return "inconclusive"
    if (
        candidate.source in {"pypi", "npm", "crates"}
        and candidate.vulnerabilities_checked
        and total >= 72
        and feature >= 12
    ):
        return "use-as-library"
    if candidate.source == "github" and total >= 80 and feature >= 16:
        return "fork"
    if total >= 65 and feature >= 10:
        return "selective-reuse"
    if total >= 50 and feature >= 8:
        return "selective-reuse"
    return "inconclusive"


def _score_coverage(candidate: Candidate) -> dict[str, float]:
    inspection_complete = bool(candidate.inspection and candidate.inspection.status == "inspected")
    inspection_dependency_known = bool(
        inspection_complete
        and candidate.source in {"github", "local"}
        and candidate.inspection
        and candidate.inspection.dependency_count is not None
    )
    test_receipt = candidate.inspection.test_receipt if candidate.inspection else None
    security_coverage = (
        (0.60 if candidate.vulnerabilities_checked else 0.0)
        + (0.25 if candidate.normalized_license else 0.0)
        + (0.15 if candidate.security_policy is not None else 0.0)
    )
    return {
        "feature_match": 1.0 if inspection_complete else 0.65 if candidate.description or candidate.topics else 0.25,
        "maintenance_activity": 1.0 if candidate.updated_at or candidate.published_at else 0.0,
        "dependency_weight": 1.0 if candidate.dependency_count is not None or inspection_dependency_known else 0.0,
        "security_posture": security_coverage,
        "test_quality": 1.0 if inspection_complete else 0.35 if candidate.test_signals else 0.0,
        "portability": 1.0 if test_receipt and test_receipt.status == "passed" else 0.70 if candidate.portability_signals else 0.40 if candidate.language else 0.0,
        "reuse_readiness": 1.0 if inspection_complete else 0.60 if candidate.repository_url and candidate.normalized_license else 0.30 if candidate.repository_url else 0.0,
        "adoption_health": 1.0
        if any(
            value is not None
            for value in (
                candidate.stars,
                candidate.downloads,
                candidate.forks,
                candidate.watchers,
                candidate.contributors,
                candidate.open_issues,
            )
        )
        else 0.0,
    }


def _recommendation_receipt(candidate: Candidate) -> None:
    blockers: list[str] = []
    checks: list[str] = []
    blockers.extend(
        f"requirement failed: {check.requirement}; {'; '.join(check.evidence)}"
        for check in candidate.requirement_checks if check.status == "fail"
    )
    if candidate.license_review_required:
        checks.append("complete MIT body recognized; review free-form copyright and surrounding text before reuse")
    if candidate.inspection and candidate.source in {"pypi", "npm", "crates", "huggingface"}:
        checks.append("verify package-specific source, tests and license; static inspection covers the repository, not a proven package subtree")
    if candidate.archived:
        blockers.append("repository is archived")
    if candidate.deprecated:
        blockers.append(candidate.deprecation_reason or "candidate is deprecated or yanked")
    if candidate.gated:
        blockers.append("artifact requires gated access")
    if candidate.disabled:
        blockers.append("artifact is disabled")
    if not candidate.license:
        blockers.append("license missing or ambiguous")
    elif not candidate.license_review_required and not is_permissive_license(candidate.normalized_license):
        blockers.append("license is outside the default permissive allowlist")
    if candidate.vulnerabilities:
        blockers.append("OSV findings require severity and remediation review")
    inspection = candidate.inspection
    receipt = inspection.test_receipt if inspection else None
    if receipt and receipt.status in {"failed", "timeout", "oom", "signaled", "zero_tests"}:
        blockers.append(f"sandboxed tests reported {receipt.status}")
    if not inspection or inspection.status != "inspected":
        checks.append("static repository inspection not completed")
    if candidate.source == "local" and inspection and inspection.status == "inspected":
        if not inspection.snapshot_sha256:
            checks.append("local snapshot unpinned; verify inspected files before reuse")
        elif inspection.worktree_dirty is not False:
            checks.append("verify local snapshot; commit alone does not establish inspected contents")
    if not candidate.vulnerabilities_checked:
        checks.append("exact package-version OSV evidence unavailable")
    if not receipt or receipt.status != "passed":
        checks.append("authorized sandbox test pass unavailable")
    checks.extend(
        text for check, text in zip(candidate.requirement_checks, candidate.constraint_checks)
        if check.status == "unknown"
    )
    checks.extend(
        f"target-environment verification unavailable for requested constraint: {check.requirement}; "
        "passing requirement check records scoped declarations only"
        for check in candidate.requirement_checks if check.status == "pass"
    )
    candidate.hard_blockers = blockers
    candidate.required_checks = list(dict.fromkeys(checks))
    if blockers:
        candidate.recommendation_status = "blocked"
    elif candidate.license_review_required:
        candidate.recommendation_status = "review-required"
    elif candidate.recommendation in _REUSE_RECOMMENDATIONS:
        candidate.recommendation_status = "ready" if not checks else "provisional"
    else:
        candidate.recommendation_status = "not-selected"


def _canonical_id(candidate: Candidate) -> str:
    if candidate.source in {"pypi", "npm", "crates"}:
        return f"{candidate.source}:{candidate.name.lower()}@{candidate.version or 'unknown'}"
    if candidate.source == "huggingface":
        return f"huggingface:{candidate.name.lower()}@{candidate.version or 'observed'}"
    commit = candidate.inspection.commit if candidate.inspection else None
    if candidate.source == "local":
        # The file URI comes from the resolved local path, not the origin.
        digest = candidate.inspection.snapshot_sha256 if candidate.inspection else None
        snapshot = f"sha256:{digest}" if digest else "observed-unpinned"
        return f"local:{candidate.url}@{commit or 'no-commit'}:{snapshot}"
    repository = (candidate.repository_url or candidate.url).lower().rstrip("/")
    return f"repo:{repository}@{commit or 'observed-unpinned'}"


def score_candidate(query: str, candidate: Candidate, *, now: datetime | None = None) -> ScoreBreakdown:
    current = now or datetime.now(timezone.utc)
    query_plan = plan_query(query)
    candidate.normalized_license = normalize_license(candidate.license, metadata=candidate.license_kind != "file")
    candidate.license_body_match = license_body_match(candidate.license)
    candidate.license_review_required = candidate.license_body_match is not None and candidate.normalized_license is None
    _record_constraint_checks(candidate, query_plan.constraints)
    scorers = {
        "feature_match": lambda: _feature_score(query_plan.core_query, candidate),
        "maintenance_activity": lambda: _maintenance_score(candidate, current),
        "dependency_weight": lambda: _dependency_score(candidate),
        "security_posture": lambda: _security_score(candidate),
        "test_quality": lambda: _test_score(candidate),
        "portability": lambda: _portability_score(candidate),
        "reuse_readiness": lambda: _reuse_score(candidate),
        "adoption_health": lambda: _adoption_score(candidate),
    }
    components: dict[str, float] = {}
    evidence: dict[str, list[str]] = {}
    for name, scorer in scorers.items():
        value, notes = scorer()
        components[name] = round(min(_COMPONENT_MAX[name], max(0.0, value)), 2)
        evidence[name] = notes
    coverage_by_component = _score_coverage(candidate)
    coverage = sum(
        _COMPONENT_MAX[name] * coverage_by_component[name] for name in _COMPONENT_MAX
    ) / 100.0
    unknown_cost = sum(
        _COMPONENT_MAX[name] * _UNKNOWN_PENALTY[name] * (1.0 - coverage_by_component[name])
        for name in _COMPONENT_MAX
    )
    total = round(sum(components.values()), 2)
    decision_score = round(max(0.0, total - unknown_cost), 2)
    for name, value in coverage_by_component.items():
        evidence[name].append(f"evidence coverage={value:.2f}")
    evidence["decision_score"] = [
        f"raw total={total:.2f}",
        f"unknown evidence cost={unknown_cost:.2f}",
        f"decision score=max(0, raw total - unknown evidence cost)={decision_score:.2f}",
    ]
    breakdown = ScoreBreakdown(
        total=total,
        components=components,
        evidence=evidence,
        coverage=round(coverage, 4),
        unknown_cost=round(unknown_cost, 2),
        decision_score=decision_score,
    )
    candidate.score = breakdown
    candidate.canonical_id = _canonical_id(candidate)
    candidate.recommendation = recommend(candidate)
    _recommendation_receipt(candidate)
    return breakdown


def candidate_rank_key(
    candidate: Candidate,
) -> tuple[int, float, float, int, float, float, str, int, str, str]:
    """Return a deterministic evidence-aware ordering key.

    Provider ``raw_relevance`` values are intentionally excluded because their
    scales are not comparable.  ``source_rank`` is capped and considered only
    after the source name, so it can order otherwise-tied results from the same
    provider without becoming a cross-provider score.
    """

    score = candidate.score
    feature = score.components.get("feature_match", 0.0) if score else 0.0
    decision = score.decision_score if score else 0.0
    total = score.total if score else 0.0
    coverage = score.coverage if score else 0.0
    blocked = (
        bool(candidate.hard_blockers)
        or candidate.recommendation == "reject"
        or candidate.recommendation_status == "blocked"
    )
    relevant = feature >= _FEATURE_RELEVANCE_THRESHOLD
    usable = (
        candidate.recommendation in _REUSE_RECOMMENDATIONS
        and candidate.recommendation_status in {"ready", "provisional"}
    )
    if blocked:
        eligibility_tier = 3
    elif relevant and usable:
        eligibility_tier = 0
    elif relevant:
        eligibility_tier = 1
    else:
        eligibility_tier = 2

    if candidate.recommendation_status == "ready":
        confidence_tier = 0
    elif candidate.inspection and candidate.inspection.status == "inspected":
        confidence_tier = 1
    elif candidate.recommendation_status == "provisional":
        confidence_tier = 2
    else:
        confidence_tier = 3

    source_rank = candidate.source_rank
    bounded_source_rank = (
        min(_SOURCE_RANK_CAP, source_rank)
        if isinstance(source_rank, int) and source_rank > 0
        else _SOURCE_RANK_CAP + 1
    )
    return (
        eligibility_tier,
        -decision,
        -feature,
        confidence_tier,
        -coverage,
        -total,
        candidate.source,
        bounded_source_rank,
        candidate.name.lower(),
        candidate.url,
    )


def rank_candidates(query: str, candidates: list[Candidate], *, now: datetime | None = None) -> list[Candidate]:
    for candidate in candidates:
        score_candidate(query, candidate, now=now)
    return sorted(candidates, key=candidate_rank_key)
