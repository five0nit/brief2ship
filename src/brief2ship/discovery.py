"""Orchestration for multi-source code and package discovery."""

from __future__ import annotations

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .discovery_checkpoint import load_checkpoint, write_checkpoint
from .discovery_http import DiscoveryHttpClient
from .discovery_decision import decide
from .discovery_inspection import RepositoryInspector
from .discovery_local import search_local
from .discovery_models import Candidate, DiscoveryConfig, DiscoveryResult, InspectionResult, SourceReceipt
from .discovery_providers import PROVIDERS, enrich_osv, search_pypi
from .discovery_query import plan_query
from .discovery_scoring import rank_candidates
from .errors import OutputError


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _latest_timestamp(*values: str | None) -> str | None:
    available = [value for value in values if value]
    parsed: list[tuple[datetime, str]] = []
    for value in available:
        try:
            observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        parsed.append((observed.astimezone(timezone.utc), value))
    if parsed:
        return max(parsed, key=lambda item: item[0])[1]
    return max(available, default=None)


def prepare_output_directory(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved.exists():
        if not resolved.is_dir():
            raise OutputError(f"discovery output is not a directory: {resolved}")
        if any(resolved.iterdir()):
            raise OutputError(f"discovery output directory must be empty: {resolved}")
    else:
        resolved.mkdir(parents=True)
    return resolved


def _merge_candidate(existing: Candidate, incoming: Candidate) -> Candidate:
    package_sources = {"pypi", "npm", "crates"}
    if incoming.source in package_sources and existing.source not in package_sources:
        primary, secondary = incoming, existing
    else:
        primary, secondary = existing, incoming
    package_scope = primary.source in package_sources and secondary.source in {"github", "local"}
    preserved = {}
    if package_scope:
        scoped_fields = (
            "description", "version", "license", "license_kind", "updated_at", "published_at", "dependency_count",
            "topics", "test_signals", "portability_signals", "reuse_signals", "downloads",
            "vulnerabilities_checked", "vulnerabilities", "vulnerability_evidence",
        )
        preserved = {name: deepcopy(getattr(primary, name)) for name in scoped_fields}
        primary.repository_evidence = {
            name: deepcopy(getattr(secondary, name))
            for name in (*scoped_fields, "source", "url", "stars", "forks", "watchers", "contributors")
        }
    primary.aliases = sorted(
        set(primary.aliases + secondary.aliases + [f"{secondary.source}:{secondary.name}", secondary.url])
    )
    if len(secondary.description) > len(primary.description):
        primary.description = secondary.description
    primary.repository_url = primary.repository_url or secondary.repository_url
    primary.local_path = primary.local_path or secondary.local_path
    primary.version = primary.version or secondary.version
    primary.license = primary.license or secondary.license
    primary.updated_at = _latest_timestamp(primary.updated_at, secondary.updated_at)
    primary.published_at = primary.published_at or secondary.published_at
    for field_name in (
        "downloads",
        "stars",
        "forks",
        "watchers",
        "contributors",
        "repository_size_kb",
    ):
        values = [value for value in (getattr(primary, field_name), getattr(secondary, field_name)) if value is not None]
        if values:
            setattr(primary, field_name, max(values))
    if secondary.open_issues_exact and not primary.open_issues_exact:
        primary.open_issues = secondary.open_issues
    elif primary.open_issues is None:
        primary.open_issues = secondary.open_issues
    elif primary.open_issues_exact and secondary.open_issues_exact:
        primary.open_issues = max(
            value
            for value in (primary.open_issues, secondary.open_issues)
            if value is not None
        )
    primary.open_issues_exact = primary.open_issues_exact or secondary.open_issues_exact
    primary.archived = primary.archived or secondary.archived
    primary.deprecated = primary.deprecated or secondary.deprecated
    primary.deprecation_reason = primary.deprecation_reason or secondary.deprecation_reason
    primary.gated = primary.gated or secondary.gated
    primary.disabled = primary.disabled or secondary.disabled
    primary.language = primary.language or secondary.language
    primary.homepage = primary.homepage or secondary.homepage
    primary.topics = sorted(set(primary.topics + secondary.topics))
    if primary.dependency_count is None:
        primary.dependency_count = secondary.dependency_count
    if primary.security_policy is None:
        primary.security_policy = secondary.security_policy
    primary.vulnerabilities_checked = (
        primary.vulnerabilities_checked or secondary.vulnerabilities_checked
    )
    primary.vulnerabilities = sorted(
        set(primary.vulnerabilities + secondary.vulnerabilities)
    )
    vulnerability_evidence = {
        str(value.get("id") or index): value
        for index, value in enumerate(
            primary.vulnerability_evidence + secondary.vulnerability_evidence
        )
    }
    primary.vulnerability_evidence = [
        vulnerability_evidence[key] for key in sorted(vulnerability_evidence)
    ]
    primary.test_signals = sorted(set(primary.test_signals + secondary.test_signals))
    primary.portability_signals = sorted(set(primary.portability_signals + secondary.portability_signals))
    primary.reuse_signals = sorted(set(primary.reuse_signals + secondary.reuse_signals))
    for name, value in preserved.items():
        setattr(primary, name, value)
    return primary


def deduplicate_candidates(candidates: list[Candidate]) -> list[Candidate]:
    merged: dict[str, Candidate] = {}
    order: list[str] = []
    for candidate in candidates:
        if candidate.source == "local":
            # A shared origin does not identify a checkout. Collapse only real
            # filesystem aliases; keep case when identity cannot be verified.
            key = f"local:path:{candidate.local_path or candidate.url}"
            if candidate.local_path:
                try:
                    info = Path(candidate.local_path).stat()
                    if info.st_ino:
                        key = f"local:directory:{info.st_dev}:{info.st_ino}"
                except OSError:
                    pass
        elif candidate.source in {"pypi", "npm", "crates", "huggingface"}:
            key = f"package:{candidate.source}:{candidate.name.lower()}@{candidate.version or 'observed'}"
        elif candidate.repository_url:
            key = f"repo:{candidate.repository_url.lower().rstrip('/')}"
        else:
            key = f"source:{candidate.source}:{candidate.name.lower()}"
        if key in merged:
            merged[key] = _merge_candidate(merged[key], candidate)
        else:
            merged[key] = deepcopy(candidate)
            order.append(key)
    values = [merged[key] for key in order]
    repository_evidence_by_repo = {
        candidate.repository_url.lower().rstrip("/"): candidate
        for candidate in values
        if candidate.source == "github" and candidate.repository_url
    }
    package_repositories = {
        candidate.repository_url.lower().rstrip("/")
        for candidate in values
        if candidate.source in {"pypi", "npm", "crates"}
        and candidate.repository_url
    }
    output: list[Candidate] = []
    for candidate in values:
        repository_key = candidate.repository_url.lower().rstrip("/") if candidate.repository_url else None
        if candidate.source == "github" and repository_key in package_repositories:
            continue
        if candidate.source in {"pypi", "npm", "crates"} and repository_key in repository_evidence_by_repo:
            candidate = _merge_candidate(
                candidate,
                deepcopy(repository_evidence_by_repo[repository_key]),
            )
        output.append(candidate)
    return output


def _inspection_priority(candidate: Candidate) -> tuple[bool, float, float, str, str]:
    """Prefer direct query fit when choosing scarce inspection slots."""
    feature_match = (
        candidate.score.components.get("feature_match", 0.0)
        if candidate.score
        else 0.0
    )
    total = candidate.score.decision_score if candidate.score else 0.0
    known_mismatch = any(check.status == "fail" for check in candidate.requirement_checks)
    observed_blocker = known_mismatch or candidate.archived or candidate.deprecated or candidate.disabled or candidate.gated or bool(candidate.vulnerabilities)
    return (observed_blocker, -feature_match, -total, candidate.source, candidate.name.lower())


def discover(
    query: str,
    config: DiscoveryConfig,
    *,
    output_dir: Path,
    cache_dir: Path | None = None,
    client: DiscoveryHttpClient | None = None,
    resume_from: Path | None = None,
    workers: int = 3,
    observation_cache: Path | None = None,
    progress: Callable[[str], None] | None = None,
) -> DiscoveryResult:
    config.validate()
    normalized_query = " ".join(query.split())
    if not 2 <= len(normalized_query) <= 300:
        raise ValueError("query must contain between 2 and 300 non-whitespace characters")
    if not 1 <= workers <= 4 or len(set(config.sources)) != len(config.sources):
        raise ValueError("use 1–4 workers and distinct sources")
    cached, source_observed_at = load_checkpoint(resume_from, normalized_query, config) if resume_from else ({}, {})
    public: dict[str, tuple[Path, DiscoveryConfig]] = {}
    if observation_cache and not config.github_token and not resume_from:
        for name in config.sources:
            if name == "local":
                continue
            scope = replace(config, sources=(name,), local_roots=())
            key = hashlib.sha256(f"v1:{name}:{config.per_source}:{normalized_query}".encode()).hexdigest()
            folder = observation_cache.expanduser() / key
            public[name] = (folder, scope)
            if not config.refresh_cache and (folder / "checkpoint.json").is_file():
                try:
                    hits, times = load_checkpoint(folder, normalized_query, scope)
                except (OSError, ValueError, OutputError):
                    continue  # corrupt optional cache: refetch, never infer absence
                cached.update(hits)
                source_observed_at.update(times)
    if config.refresh_cache:
        cached.pop("pypi", None)
        source_observed_at.pop("pypi", None)
    destination = prepare_output_directory(output_dir)
    started_at = _now()
    query_plan = plan_query(normalized_query)
    http = client or DiscoveryHttpClient(
        timeout=config.timeout,
        total_timeout=config.total_timeout,
        github_token=config.github_token,
    )
    cache = cache_dir or Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "brief2ship"
    candidates: list[Candidate] = []
    receipts: list[SourceReceipt] = []
    observations: dict[str, tuple[list[Candidate], SourceReceipt]] = {}

    def fetch(source: str) -> tuple[list[Candidate], SourceReceipt, str]:
        try:
            if source in cached:
                found, receipt = deepcopy(cached[source])
            elif source == "local":
                found, receipt = search_local(
                    normalized_query,
                    config.local_roots,
                    limit=config.per_source,
                    timeout_seconds=config.total_timeout,
                )
            elif source == "pypi":
                found, receipt = search_pypi(
                    normalized_query,
                    config.per_source,
                    http,
                    cache_dir=cache,
                    refresh=config.refresh_cache,
                )
            else:
                found, receipt = PROVIDERS[source](normalized_query, config.per_source, http)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            found = []
            receipt = SourceReceipt(source, "failed", config.per_source, error=f"invalid source response: {exc}")
        return found, receipt, _now()

    # Share network deadline, but merge and write in stable request order.
    with ExitStack() as resources:
        if progress:
            for name in config.sources:
                progress(f"{name}: {'reusing checkpoint' if name in cached else 'searching'}")
        if workers > 1 and len(config.sources) > 1:
            pool = resources.enter_context(ThreadPoolExecutor(max_workers=workers))
            results = pool.map(fetch, config.sources)
        else:
            results = map(fetch, config.sources)
        for source, (found, receipt, observed) in zip(config.sources, results, strict=True):
            candidates.extend(found)
            if not receipt.queries:
                receipt.queries = [normalized_query]
            for ordinal, item in enumerate(found, 1):
                if item.source_rank is None:
                    item.source_rank = ordinal
            receipts.append(receipt)
            observations[source] = (deepcopy(found), deepcopy(receipt))
            if source not in cached:
                source_observed_at[source] = observed
                if source in public and receipt.status == "ok" and not receipt.error:
                    directory, scope = public[source]
                    try:
                        write_checkpoint(directory, normalized_query, scope, {source: observations[source]},
                                         source_observed_at=source_observed_at)
                    except (OSError, ValueError, OutputError):
                        receipt.warnings.append("could not save optional observation cache")
            write_checkpoint(destination, normalized_query, config, observations, source_observed_at=source_observed_at)
            if progress:
                progress(f"{source}: {receipt.status}; {len(found)} candidates; checkpoint saved")
    candidates = deduplicate_candidates(candidates)
    limitations = [
        "scores compare observed public metadata; missing evidence remains explicit",
        "registry popularity is supporting evidence, not proof of implementation quality",
        "JavaScript client challenges are not bypassed; PyPI uses official project JSON and bounded index lookup",
        "repository tests never execute unless both test_top and allow_untrusted_tests are set",
        "local workspace discovery is read-only and bounded; receipts may contain local paths",
    ]
    for candidate in candidates:
        warning = enrich_osv(candidate, http)
        if warning and candidate.source in {"pypi", "npm", "crates"}:
            limitations.append(f"OSV {candidate.source}:{candidate.name}: {warning}")
    ranked = rank_candidates(normalized_query, candidates)
    inspected: list[tuple[Candidate, str]] = []
    if config.inspect_top:
        inspector = RepositoryInspector(http, destination / "worktrees")
        shortlist = sorted(ranked, key=_inspection_priority)[: config.inspect_top]
        for index, candidate in enumerate(shortlist):
            feature = candidate.score.components.get("feature_match", 0) if candidate.score else 0
            reason = f"slot {index + 1}: observed blockers last, feature fit {feature:.2f}/25, then confidence-adjusted score"
            if progress:
                progress(f"inspecting candidate {index + 1}/{len(shortlist)}")
            try:
                candidate.inspection = inspector.inspect(candidate, run_tests=index < config.test_top)
            except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
                candidate.inspection = InspectionResult(
                    repository_url=candidate.repository_url or candidate.url,
                    status="failed",
                    warnings=[f"candidate inspection failed: {type(exc).__name__}: {exc}"],
                )
            inspected.append((candidate, reason))
        ranked = rank_candidates(normalized_query, ranked)
    decision = decide(ranked, receipts)
    # A selected candidate must remain visible even when only one row is shown.
    displayed = ranked[: config.limit]
    if decision.selected_id and not any(item.canonical_id == decision.selected_id for item in displayed):
        selected = next(item for item in ranked if item.canonical_id == decision.selected_id)
        displayed = [selected, *displayed[: config.limit - 1]]
    config_receipt = {
        "sources": list(config.sources),
        "local_roots": [
            str(Path(value).expanduser().resolve()) for value in config.local_roots
        ],
        "per_source": config.per_source,
        "limit": config.limit,
        "timeout": config.timeout,
        "total_timeout": config.total_timeout,
        "inspect_top": config.inspect_top,
        "test_top": config.test_top,
        "allow_untrusted_tests": config.allow_untrusted_tests,
        "refresh_cache": config.refresh_cache,
        "github_token_used": bool(config.github_token),
        "resumed_from": str(resume_from.expanduser().resolve()) if resume_from else None,
        "source_observed_at": source_observed_at,
    }
    return DiscoveryResult(
        query=normalized_query,
        started_at=started_at,
        completed_at=_now(),
        config=config_receipt,
        candidates=displayed,
        sources=receipts,
        overall_recommendation=decision.recommendation,
        recommendation_reason=decision.reason,
        limitations=sorted(set(limitations)),
        evaluated_candidates=ranked,
        selected_candidate_id=decision.selected_id,
        decision_status=decision.status,
        discovery_status=decision.discovery_status,
        incomplete_reasons=decision.incomplete_reasons,
        query_plan=asdict(query_plan),
        inspection_decisions=[{
            "candidate_id": item.canonical_id or item.name,
            "candidate": item.name,
            "reason": reason,
            "status": item.inspection.status if item.inspection else "not-run",
        } for item, reason in inspected],
    )
