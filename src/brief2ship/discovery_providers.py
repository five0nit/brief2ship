"""Free public discovery providers for code and package ecosystems."""

from __future__ import annotations

import codecs
import gzip
import json
import math
import os
import re
import tempfile
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from .discovery_http import DiscoveryHttpClient, DiscoveryHttpStatusError, DiscoverySourceError
from .discovery_models import Candidate, SourceReceipt
from .discovery_query import plan_query

_GITHUB_API = "https://api.github.com"
_PYPI_SIMPLE = "https://pypi.org/simple/"
_OSV_API = "https://api.osv.dev/v1/query"
_NAME_STOPWORDS = {"a", "an", "and", "for", "of", "or", "the", "to", "with"}

# These are discovery leads, not endorsements or inferred package evidence.
# Normally hints must occur in the Simple index. If that index is incomplete,
# bounded direct JSON lookups may verify hints instead; coverage stays partial.
_PYPI_PACKAGE_HINTS = (
    ("web scraping", ({"web", "html"}, {"scraper", "scraping", "crawler", "crawling", "extraction"}),
     ("scrapy", "beautifulsoup4", "trafilatura")),
    ("command-line arguments", ({"command", "cli"}, {"line", "parser", "parsing", "arguments"}),
     ("click", "typer", "docopt")),
    ("HTTP clients", ({"http", "https"}, {"client", "clients", "requests"}),
     ("httpx", "requests", "aiohttp")),
    ("PDF extraction", ({"pdf"}, {"text", "extract", "extraction", "parser", "parsing"}),
     ("pypdf", "pdfplumber", "pymupdf")),
    ("tabular data", ({"tabular", "dataframe", "dataframes"},),
     ("pandas", "polars")),
    ("retry and backoff", ({"retry", "retries", "retrying"}, {"backoff", "exponential"}),
     ("tenacity", "backoff", "retrying")),
)
_PYPI_HINT_LIMIT = 6
_PYPI_DETAIL_LIMIT = 60
_PYPI_DESCRIPTION_CHARS = 16_384
_PYPI_INDEX_BYTES = 50_000_000
_PYPI_NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,198}[A-Za-z0-9])?\Z")
_PYPI_GENERIC_TERMS = {
    "app", "apps", "application", "applications", "framework", "frameworks",
    "library", "libraries", "module", "modules", "package", "packages",
    "project", "projects", "solution", "solutions", "tool", "tools", "python",
}


def _rate_limit_remaining(headers: dict[str, str]) -> int | None:
    direct = headers.get("x-ratelimit-remaining")
    if direct and direct.isdigit():
        return int(direct)
    standard = headers.get("ratelimit") or ""
    match = re.search(r"(?:^|;)r=(\d+)(?:;|$)", standard.replace('"', ""))
    return int(match.group(1)) if match else None


_CACHE_MAX_AGE = 7 * 24 * 60 * 60


class _SimpleNamesParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._inside = False
        self._name = ""
        self._html = False
        self._closed_html = False
        self._tail = ""
        self.names: list[str] = []

    def feed(self, data: str) -> None:
        self._tail = (self._tail + data).rstrip()[-256:]
        super().feed(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002
        if tag.lower() == "a":
            if self._inside:
                raise ValueError("nested package-name anchor")
            self._inside = True
            self._name = ""
        elif tag.lower() == "html":
            self._html = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a":
            if self._inside:
                value = self._name.strip()
                if not _PYPI_NAME_RE.fullmatch(value):
                    raise ValueError("invalid package name in Simple index")
                self.names.append(value)
            self._inside = False
            self._name = ""
        elif tag.lower() == "html":
            self._closed_html = True

    def handle_data(self, data: str) -> None:
        if self._inside:
            self._name += data
            if len(self._name) > 256:
                raise ValueError("oversized package-name anchor")
        elif "<" in data:
            raise ValueError("incomplete Simple index markup")

    def finish(self) -> None:
        # close() flushes buffered tags even on Python versions that defer
        # parsing tiny feeds. Check the expected final boundary independently:
        # some HTMLParser versions silently discard unfinished trailing tags.
        self.close()
        expected_end = "</html>" if self._html else "</a>"
        if (
            self._inside or self.rawdata.strip()
            or (self._html and not self._closed_html)
            or not self._tail.rstrip().lower().endswith(expected_end)
        ):
            raise ValueError("incomplete Simple index document")


def canonical_repository_url(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip().replace("git+https://", "https://").replace("git://", "https://")
    if cleaned.startswith("github:"):
        cleaned = "https://github.com/" + cleaned.split(":", 1)[1]
    if cleaned.startswith("git@github.com:"):
        cleaned = "https://github.com/" + cleaned.split(":", 1)[1]
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    host = parts.hostname.lower()
    if host not in {"github.com", "www.github.com"}:
        try:
            port = parts.port
        except ValueError:
            return None
        display_host = f"[{host}]" if ":" in host else host
        default_port = 443 if parts.scheme == "https" else 80
        netloc = display_host if port in {None, default_port} else f"{display_host}:{port}"
        path = parts.path.rstrip("/").removesuffix(".git")
        return urlunsplit((parts.scheme, netloc, path or "/", "", ""))
    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) < 2:
        return None
    owner, repo = segments[0], segments[1].removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        return None
    return urlunsplit(("https", "github.com", f"/{owner}/{repo}", "", ""))


def _repository_from_mapping(mapping: Any) -> str | None:
    if isinstance(mapping, str):
        return canonical_repository_url(mapping)
    if isinstance(mapping, dict):
        return canonical_repository_url(str(mapping.get("url") or ""))
    return None


def _record_partial(receipt: SourceReceipt, message: str) -> None:
    receipt.status = "partial"
    receipt.warnings.append(message)
    receipt.error = f"{receipt.error}; {message}" if receipt.error else message


def _github_candidate(item: dict[str, Any]) -> Candidate:
    license_data = item.get("license") or {}
    return Candidate(
        source="github",
        name=str(item.get("full_name") or item.get("name") or "unknown"),
        url=str(item.get("html_url") or ""),
        repository_url=canonical_repository_url(item.get("html_url")),
        description=str(item.get("description") or ""),
        homepage=str(item.get("homepage") or "") or None,
        license=str(license_data.get("spdx_id") or "") or None,
        updated_at=item.get("pushed_at") or item.get("updated_at"),
        published_at=item.get("created_at"),
        stars=int(item.get("stargazers_count") or 0),
        forks=int(item.get("forks_count") or 0),
        open_issues=int(item.get("open_issues_count") or 0),
        repository_size_kb=int(item.get("size") or 0),
        archived=bool(item.get("archived")),
        language=item.get("language"),
        topics=[str(value) for value in item.get("topics") or []],
        raw_relevance=float(item.get("score") or 0),
        aliases=[str(item.get("id"))] if item.get("id") is not None else [],
    )


def _name_tokens(value: str) -> set[str]:
    return {
        token
        for token in re.findall(
            r"[a-z0-9]+",
            value.lower().replace("_", "-").replace(".", "-"),
        )
        if len(token) > 1 and token not in _NAME_STOPWORDS
    }


def search_github(
    query: str,
    limit: int,
    client: DiscoveryHttpClient,
) -> tuple[list[Candidate], SourceReceipt]:
    planned_queries = plan_query(query).variants[:3]
    receipt = SourceReceipt("github", "ok", limit)
    candidates_by_key: dict[str, Candidate] = {}
    fusion_scores: dict[str, float] = {}
    best_ranks: dict[str, int] = {}
    first_seen: dict[str, int] = {}
    remaining_values: list[int] = []
    failures: list[str] = []
    private_count = 0
    low_rate_limit = False
    successful_queries = 0

    for query_index, planned_query in enumerate(planned_queries):
        endpoint = (
            f"{_GITHUB_API}/search/repositories?"
            f"{urlencode({'q': planned_query, 'per_page': limit, 'page': 1})}"
        )
        receipt.queries.append(planned_query)
        receipt.endpoints.append(endpoint)
        try:
            data, payload = client.get_json(
                endpoint,
                headers={
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
        except DiscoverySourceError as exc:
            message = f"query {planned_query!r}: {exc}"
            failures.append(message)
            receipt.warnings.append(message)
            continue
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            message = f"query {planned_query!r}: response had no repository items"
            failures.append(message)
            receipt.warnings.append(message)
            continue

        successful_queries += 1
        remaining = _rate_limit_remaining(payload.headers)
        if remaining is not None:
            remaining_values.append(remaining)
        low_rate_limit = low_rate_limit or payload.headers.get("x-ratelimit-limit") == "10"

        public_rank = 0
        for item in data["items"]:
            if not isinstance(item, dict):
                continue
            if item.get("private"):
                private_count += 1
                continue
            public_rank += 1
            candidate = _github_candidate(item)
            identity = (candidate.repository_url or candidate.name).lower().rstrip("/")
            if not identity:
                continue
            if identity not in candidates_by_key:
                candidates_by_key[identity] = candidate
                first_seen[identity] = query_index
                best_ranks[identity] = public_rank
                fusion_scores[identity] = 0.0
            fusion_scores[identity] += 1.0 / (60 + public_rank)
            best_ranks[identity] = min(best_ranks[identity], public_rank)

    ordered_keys = sorted(
        candidates_by_key,
        key=lambda key: (
            -fusion_scores[key],
            best_ranks[key],
            first_seen[key],
            candidates_by_key[key].name.lower(),
        ),
    )[:limit]
    candidates = [candidates_by_key[key] for key in ordered_keys]
    for source_rank, candidate in enumerate(candidates, start=1):
        candidate.source_rank = source_rank

    receipt.returned = len(candidates)
    receipt.rate_limit_remaining = min(remaining_values) if remaining_values else None
    if successful_queries == 0:
        receipt.status = "failed"
        receipt.error = "; ".join(failures) or "all GitHub queries failed"
    elif failures:
        receipt.status = "partial"
    if low_rate_limit:
        receipt.warnings.append(
            "unauthenticated GitHub rate limit is low; set GH_TOKEN or GITHUB_TOKEN"
        )
    if private_count:
        receipt.warnings.append(f"filtered {private_count} private GitHub result(s)")
    return candidates, receipt


def _load_pypi_names(
    client: DiscoveryHttpClient,
    cache_dir: Path,
    refresh: bool,
    warnings: list[str],
) -> tuple[list[str], str | None]:
    cache = cache_dir / "pypi-simple-names.json.gz"
    if cache.is_file() and not refresh and time.time() - cache.stat().st_mtime <= _CACHE_MAX_AGE:
        try:
            with gzip.open(cache, "rb") as handle:
                content = handle.read(_PYPI_INDEX_BYTES + 1)
            if len(content) > _PYPI_INDEX_BYTES:
                raise ValueError("decompressed name cache exceeded byte cap")
            values = json.loads(content)
            if not isinstance(values, list) or not values or any(
                not isinstance(value, str) or not _PYPI_NAME_RE.fullmatch(value)
                for value in values
            ):
                raise ValueError("invalid package-name cache")
            warnings.append(f"PyPI name cache hit: {len(values)} validated package names; no index request")
            return values, None
        except (OSError, EOFError, ValueError, RecursionError) as exc:
            warnings.append(f"PyPI name cache unreadable; refreshing: {exc}")
    names: list[str] | None = None
    html_body: bytes | None = None
    # The JSON representation is smaller and substantially cheaper to parse
    # than a million HTML anchors. Keep the original byte limit, not a moving
    # cap that grows with the registry. HTML streaming remains a bounded
    # fallback, with explicit incomplete coverage when neither route finishes.
    try:
        payload = client.request(
            _PYPI_SIMPLE,
            headers={"Accept": "application/vnd.pypi.simple.v1+json"},
            max_bytes=_PYPI_INDEX_BYTES,
        )
        if payload.body.lstrip().startswith(b"<"):
            # Some injected or legacy transports ignore content negotiation.
            html_body = payload.body
        else:
            if len(payload.body) > _PYPI_INDEX_BYTES:
                raise DiscoverySourceError(f"source exceeded byte cap of {_PYPI_INDEX_BYTES}")
            data = payload.json()
            projects = data.get("projects") if isinstance(data, dict) else None
            if not isinstance(projects, list) or not projects:
                raise ValueError("Simple JSON index had no projects")
            names = []
            for project in projects:
                name = project.get("name") if isinstance(project, dict) else None
                if not isinstance(name, str) or not _PYPI_NAME_RE.fullmatch(name):
                    raise ValueError("invalid package name in Simple JSON index")
                names.append(name)
            del projects, data, payload
    except (DiscoverySourceError, ValueError, RecursionError) as exc:
        names = None
        warnings.append(f"PyPI Simple JSON unavailable; trying bounded HTML stream: {exc}")
    if names is None:
        parser = _SimpleNamesParser()
        decoder = codecs.getincrementaldecoder("utf-8")()

        def consume(chunk: bytes) -> None:
            parser.feed(decoder.decode(chunk))
            if len(parser.rawdata) > 65_536:
                raise ValueError("oversized unfinished Simple index markup")

        try:
            if html_body is None:
                payload = client.request(
                    _PYPI_SIMPLE,
                    headers={"Accept": "application/vnd.pypi.simple.v1+html"},
                    max_bytes=_PYPI_INDEX_BYTES,
                    on_chunk=consume,
                )
                html_body = payload.body
            # Compatibility with injected transports returning a bounded body.
            if html_body:
                for offset in range(0, min(len(html_body), _PYPI_INDEX_BYTES), 65_536):
                    consume(html_body[offset:min(offset + 65_536, _PYPI_INDEX_BYTES)])
                if len(html_body) > _PYPI_INDEX_BYTES:
                    raise DiscoverySourceError(f"source exceeded byte cap of {_PYPI_INDEX_BYTES}")
            parser.feed(decoder.decode(b"", final=True))
            parser.finish()
        except (DiscoverySourceError, ValueError) as exc:
            return parser.names, f"PyPI Simple index coverage incomplete: {exc}; partial index is not cached"
        names = parser.names
    if not names:
        raise DiscoverySourceError("PyPI Simple index contained no package names")
    temporary: str | None = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".pypi-names.", suffix=".tmp", dir=cache_dir)
        os.close(descriptor)
        with gzip.open(temporary, "wt", encoding="utf-8") as handle:
            json.dump(names, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporary, cache)
        temporary = None
    except OSError as exc:
        warnings.append(f"PyPI cache write skipped: {exc}")
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return names, None


def _pypi_repository(info: dict[str, Any]) -> str | None:
    project_urls = info.get("project_urls") or {}
    if isinstance(project_urls, dict):
        prioritized = sorted(
            project_urls.items(),
            key=lambda item: (0 if any(word in str(item[0]).lower() for word in ("source", "repository", "github")) else 1, str(item[0])),
        )
        for _, value in prioritized:
            repository = canonical_repository_url(str(value))
            if repository:
                return repository
    return canonical_repository_url(info.get("home_page"))


def _pypi_runtime_dependency_count(requires: object) -> int | None:
    if not isinstance(requires, list) or any(
        not isinstance(value, str) for value in requires
    ):
        return None
    return sum(1 for value in requires if "extra ==" not in value.lower())


def _pypi_name_key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pypi_direct_name(query: str) -> str | None:
    # A syntactically valid name is not automatically an identity request:
    # e.g. retry, http-client and web_scraper must still compare topic results.
    if not _PYPI_NAME_RE.fullmatch(query):
        return None
    topical = _PYPI_GENERIC_TERMS | _NAME_STOPWORDS | {
        term for _, groups, _ in _PYPI_PACKAGE_HINTS for group in groups for term in group
    }
    tokens = set(re.findall(r"[a-z0-9]+", query.lower()))
    return _pypi_name_key(query) if tokens - topical else None


def _pypi_search_terms(query: str) -> set[str]:
    terms = _name_tokens(query)
    # Registry/runtime and artifact boilerplate must not spend the hydration
    # budget or win metadata ranking ahead of a meaningful topic. Retain a
    # generic-only fallback; exact identity is checked separately from tokens.
    return terms - _PYPI_GENERIC_TERMS or terms - {"python"} or terms


def _pypi_shortlist(
    query: str, names: list[str], budget: int, warnings: list[str],
    *, incomplete: bool = False,
) -> tuple[list[str], dict[str, str]]:
    terms = _pypi_search_terms(query)
    canonical_names = {_pypi_name_key(name): name for name in names}
    exact_key = _pypi_name_key(query)
    matches = []
    for key, name in canonical_names.items():
        name_terms = _name_tokens(name)
        overlap = len(terms & name_terms)
        exact_name = int(key == exact_key)
        if exact_name or overlap:
            matches.append((exact_name, int(terms <= name_terms), overlap, name))
    ranked_names = [
        name for _, _, _, name in sorted(
            matches, key=lambda item: (-item[0], -item[1], -item[2], item[3].lower())
        )
    ]
    hinted_names: list[str] = []
    hint_concepts: dict[str, str] = {}
    for concept, required_groups, hints in _PYPI_PACKAGE_HINTS:
        if not all(terms & group for group in required_groups):
            continue
        observed = [
            canonical_names.get(name, name) for name in hints
            if name in canonical_names or incomplete
        ]
        added = [name for name in observed if name not in hinted_names][:_PYPI_HINT_LIMIT - len(hinted_names)]
        if added:
            hinted_names.extend(added)
            hint_concepts.update(dict.fromkeys(added, concept))
            warnings.append(
                f"PyPI curated discovery hints for {concept}: {', '.join(added)}; not endorsements"
                + ("; incomplete index fallback requires direct JSON identity verification" if incomplete else "")
            )
        if len(hinted_names) >= _PYPI_HINT_LIMIT:
            break
    # Alternate both routes so numerous lexical matches cannot starve hints,
    # and hints cannot replace the normal name search.
    shortlist: list[str] = []
    for index in range(max(len(ranked_names), len(hinted_names))):
        for group in (ranked_names, hinted_names):
            if index < len(group) and group[index] not in shortlist:
                shortlist.append(group[index])
                if len(shortlist) >= budget:
                    return shortlist, hint_concepts
    return shortlist, hint_concepts


def _pypi_supporting_excerpts(value: str, terms: set[str]) -> list[str]:
    excerpts: list[str] = []
    for term in sorted(terms)[:3]:
        match = re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", value, re.IGNORECASE)
        if match:
            excerpt = value[max(0, match.start() - 100):match.start() + 140]
            if excerpt not in excerpts:
                excerpts.append(excerpt)
    return excerpts


def _pypi_metadata_fit(
    query: str, name: str, info: dict[str, Any]
) -> tuple[tuple[int, int, int], dict[str, Any]]:
    terms = _pypi_search_terms(query)
    name_terms = _name_tokens(name)
    keywords = info.get("keywords") or ""
    if isinstance(keywords, list):
        keywords = " ".join(str(value) for value in keywords)
    summary = str(info.get("summary") or "")
    keywords = str(keywords)
    summary_terms = _name_tokens(summary)
    keyword_terms = _name_tokens(keywords)
    short_terms = summary_terms | keyword_terms
    description = str(info.get("description") or "")[:_PYPI_DESCRIPTION_CHARS]
    description_terms = _name_tokens(description)
    exact_name = int(_pypi_name_key(query) == _pypi_name_key(name))
    coverage = len(terms & (name_terms | short_terms | description_terms))
    weighted = 3 * len(terms & name_terms) + 2 * len(terms & short_terms) + len(terms & description_terms)
    evidence = {
        "query_terms": sorted(terms),
        "ignored_query_terms": sorted(_name_tokens(query) - terms),
        "matched_terms": {
            "name": sorted(terms & name_terms),
            "summary": sorted(terms & summary_terms),
            "keywords": sorted(terms & keyword_terms),
            "description": sorted(terms & description_terms),
        },
        "rank_basis": {
            "exact_name": exact_name,
            "term_coverage": coverage,
            "weighted_matches": weighted,
            "weights": {"name": 3, "summary_or_keywords": 2, "description": 1},
        },
        "description_characters_considered": len(description),
        "supporting_excerpts": {
            "summary": _pypi_supporting_excerpts(summary, terms & summary_terms),
            "keywords": _pypi_supporting_excerpts(keywords, terms & keyword_terms),
            "description": _pypi_supporting_excerpts(description, terms & description_terms),
        },
    }
    return (exact_name, coverage, weighted), evidence


def _pypi_preserve_hint_route(
    ranked: list[Candidate], limit: int, warnings: list[str]
) -> list[Candidate]:
    candidates = ranked[:limit]
    if limit < 2:
        return candidates
    for candidate in ranked:
        evidence = candidate.retrieval_evidence
        routes = evidence["routes"]
        if "package-name-match" in routes or not any(route.startswith("curated-hint:") for route in routes):
            continue
        fields = evidence["matched_terms"]
        metadata_terms = set(fields["summary"]) | set(fields["keywords"]) | set(fields["description"])
        minimum = min(2, len(evidence["query_terms"]))
        if len(metadata_terms) < max(1, minimum):
            continue
        # The highest-ranked eligible alternative gets one slot, but an exact
        # package-name request remains protected regardless of hint relevance.
        if candidate not in candidates:
            replacement = next(
                (index for index in reversed(range(len(candidates)))
                 if not candidates[index].retrieval_evidence["rank_basis"]["exact_name"]),
                None,
            )
            if replacement is None:
                return candidates
            displaced = candidates[replacement].name
            candidates[replacement] = candidate
            evidence["pool_selection"] = {
                "policy": "reserve-one-metadata-relevant-non-name-hint",
                "reason": "preserve a second retrieval route in the bounded comparison pool",
                "metadata_matching_terms": sorted(metadata_terms),
                "minimum_metadata_matches": max(1, minimum),
                "replaced_candidate": displaced,
                "exact_package_name_matches_protected": True,
            }
            warnings.append(
                f"PyPI comparison diversity reserved one slot for {candidate.name} over {displaced}: "
                f"observed metadata matches {', '.join(sorted(metadata_terms))}; "
                "this preserves a non-name hint route, not a reuse endorsement."
            )
        break
    return candidates


def search_pypi(
    query: str,
    limit: int,
    client: DiscoveryHttpClient,
    *,
    cache_dir: Path,
    refresh: bool = False,
) -> tuple[list[Candidate], SourceReceipt]:
    search_query = plan_query(query).core_query
    receipt = SourceReceipt(
        "pypi",
        "ok",
        limit,
        queries=[search_query],
    )
    try:
        budget = min(_PYPI_DETAIL_LIMIT, max(limit * 3, 3))
        direct_name = _pypi_direct_name(query.strip())
        direct_data = None
        direct_attempted = False
        if direct_name:
            endpoint = f"https://pypi.org/pypi/{quote(direct_name, safe='')}/json"
            receipt.endpoints.append(endpoint)
            direct_attempted = True
            try:
                data, _ = client.get_json(endpoint, max_bytes=3_000_000)
                info = data.get("info") if isinstance(data, dict) else None
                observed = info.get("name") if isinstance(info, dict) else None
                if not isinstance(observed, str) or _pypi_name_key(observed) != direct_name:
                    _record_partial(receipt, f"{direct_name}: package detail identity was missing or mismatched")
                else:
                    direct_data = data
            except DiscoveryHttpStatusError as exc:
                if exc.status != 404:
                    _record_partial(receipt, f"{direct_name}: {exc}")
            except DiscoverySourceError as exc:
                _record_partial(receipt, f"{direct_name}: {exc}")
        incomplete = None
        if direct_data is not None and direct_name is not None:
            ranked_names, hint_concepts = [direct_name], {}
            receipt.warnings.append(
                "PyPI exact package identity verified by bounded direct JSON lookup; "
                "Simple index and topical alternatives were not queried."
            )
        else:
            receipt.endpoints.append(_PYPI_SIMPLE)
            names, incomplete = _load_pypi_names(client, cache_dir, refresh, receipt.warnings)
            if incomplete:
                _record_partial(receipt, incomplete)
            if direct_attempted:
                names = [name for name in names if _pypi_name_key(name) != direct_name]
            ranked_names, hint_concepts = _pypi_shortlist(
                search_query, names, budget - int(direct_attempted), receipt.warnings,
                incomplete=bool(incomplete),
            )
        ignored_terms = _name_tokens(search_query) - _pypi_search_terms(search_query)
        if ignored_terms:
            receipt.warnings.append(
                f"PyPI topic matching ignores generic query terms: {', '.join(sorted(ignored_terms))}; "
                "exact package-name identity remains protected."
            )
        if direct_data is None:
            receipt.warnings.append(
                f"PyPI retrieval uses observed package-name matches plus at most {_PYPI_HINT_LIMIT} curated hints; "
                f"hydrating {len(ranked_names)} name(s), capped at {budget} JSON requests including any direct probe. "
                "Ranks use observed names, summaries, keywords and the first "
                f"{_PYPI_DESCRIPTION_CHARS} description characters; this is not full-text index search or exhaustive coverage. "
                "Limits of at least two preserve one metadata-relevant non-name hint when available, without displacing exact package names."
            )
        ranked_candidates: list[tuple[tuple[int, int, int], Candidate]] = []
        for name in ranked_names:
            endpoint = f"https://pypi.org/pypi/{quote(name, safe='')}/json"
            if direct_data is not None:
                data = direct_data
            else:
                receipt.endpoints.append(endpoint)
                try:
                    data, _ = client.get_json(endpoint, max_bytes=3_000_000)
                except DiscoverySourceError as exc:
                    _record_partial(receipt, f"{name}: {exc}")
                    continue
            if not isinstance(data, dict) or not isinstance(data.get("info"), dict):
                _record_partial(receipt, f"{name}: package detail had no info object")
                continue
            info = data["info"]
            observed_name = info.get("name")
            if not isinstance(observed_name, str) or _pypi_name_key(observed_name) != _pypi_name_key(name):
                _record_partial(receipt, f"{name}: package detail identity was missing or mismatched")
                continue
            requires = info.get("requires_dist")
            if requires is not None and (
                not isinstance(requires, list)
                or any(not isinstance(value, str) for value in requires)
            ):
                receipt.warnings.append(
                    f"{name}: requires_dist was malformed; dependency count is unknown"
                )
            releases = data.get("releases") or {}
            version = str(info.get("version") or "") or None
            upload_time = None
            if version and isinstance(releases, dict):
                files = releases.get(version) or []
                if files and isinstance(files[0], dict):
                    upload_time = files[0].get("upload_time_iso_8601")
            candidate = Candidate(
                source="pypi",
                name=observed_name,
                url=str(info.get("package_url") or f"https://pypi.org/project/{name}/"),
                repository_url=_pypi_repository(info),
                description=str(info.get("summary") or ""),
                version=version,
                license=str(info.get("license_expression") or info.get("license") or "") or None,
                updated_at=upload_time,
                published_at=upload_time,
                language="Python",
                topics=(
                    [str(value) for value in info.get("keywords") or []]
                    if isinstance(info.get("keywords"), list)
                    else str(info.get("keywords") or "").split()
                ),
                dependency_count=_pypi_runtime_dependency_count(requires),
                reuse_signals=["package metadata", "installable package"],
            )
            fit, evidence = _pypi_metadata_fit(search_query, name, info)
            routes = []
            if evidence["rank_basis"]["exact_name"] or evidence["matched_terms"]["name"]:
                routes.append("package-name-match")
            if name in hint_concepts:
                routes.append(f"curated-hint:{hint_concepts[name]}")
            # A curated lead alone is not candidate evidence. Apply eligibility
            # before slicing the ranked pool, including when slots are empty.
            if "package-name-match" not in routes and not any(
                evidence["matched_terms"][field] for field in ("summary", "keywords", "description")
            ):
                receipt.warnings.append(
                    f"PyPI filtered {name}: curated hint had no observed matching terms "
                    "in its summary, keywords or bounded description."
                )
                continue
            candidate.retrieval_evidence = {
                "method": "direct-package-json" if direct_data is not None else "bounded-name-index-and-curated-hints",
                "index_coverage": "not-requested" if direct_data is not None else "incomplete" if incomplete else "complete",
                "routes": routes,
                "query": search_query,
                "metadata_url": endpoint,
                "hydration_budget": budget,
                "hydration_shortlist_count": len(ranked_names),
                **evidence,
            }
            ranked_candidates.append((fit, candidate))
        ranked = [
            candidate
            for _, candidate in sorted(
                ranked_candidates,
                key=lambda item: (-item[0][0], -item[0][1], -item[0][2], item[1].name.lower()),
            )
        ]
        candidates = _pypi_preserve_hint_route(ranked, limit, receipt.warnings)
        for source_rank, candidate in enumerate(candidates, start=1):
            candidate.source_rank = source_rank
        receipt.returned = len(candidates)
        return candidates, receipt
    except DiscoverySourceError as exc:
        receipt.status = "failed"
        receipt.error = str(exc)
        return [], receipt


def search_npm(query: str, limit: int, client: DiscoveryHttpClient) -> tuple[list[Candidate], SourceReceipt]:
    query = plan_query(query).core_query
    endpoint = f"https://registry.npmjs.org/-/v1/search?{urlencode({'text': query, 'size': limit})}"
    receipt = SourceReceipt("npm", "ok", limit, endpoints=[endpoint], queries=[query])
    try:
        data, _ = client.get_json(endpoint)
        objects = data.get("objects") if isinstance(data, dict) else None
        if not isinstance(objects, list):
            raise DiscoverySourceError("npm response had no objects")
        candidates: list[Candidate] = []
        for entry in objects[:limit]:
            package = entry.get("package") if isinstance(entry, dict) else None
            if not isinstance(package, dict):
                continue
            name = str(package.get("name") or "")
            detail_url = f"https://registry.npmjs.org/{quote(name, safe='')}"
            detail: dict[str, Any] = {}
            hydrated = False
            receipt.endpoints.append(detail_url)
            try:
                detail_data, _ = client.get_json(detail_url, max_bytes=8_000_000)
                if isinstance(detail_data, dict):
                    detail = detail_data
                    hydrated = True
                else:
                    _record_partial(receipt, f"{name}: package detail was malformed")
            except DiscoverySourceError as exc:
                _record_partial(receipt, f"{name}: {exc}")
            version = str(package.get("version") or "") or None
            versions = detail.get("versions")
            raw_version = versions.get(version) if isinstance(versions, dict) and version else None
            version_known = hydrated and isinstance(raw_version, dict)
            version_data = raw_version if isinstance(raw_version, dict) else {}
            # A missing field in a known version means none; a missing version
            # or malformed field means unknown. Never reward failed hydration.
            dependencies = version_data.get("dependencies", {}) if version_known else None
            dependency_count = None
            if isinstance(dependencies, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in dependencies.items()):
                dependency_count = len(dependencies)
            elif version_known:
                _record_partial(receipt, f"{name}: dependencies malformed; count unknown")
            else:
                _record_partial(receipt, f"{name}: version {version or 'unknown'} metadata unavailable; dependency count unknown")
            dev_dependencies = version_data.get("devDependencies") or {}
            scripts = version_data.get("scripts") or {}
            deprecation_reason = str(version_data.get("deprecated") or detail.get("deprecated") or "")
            links = package.get("links") or {}
            repository = _repository_from_mapping(version_data.get("repository")) or canonical_repository_url(links.get("repository"))
            score_data = entry.get("score") or {}
            candidates.append(
                Candidate(
                    source="npm",
                    name=name,
                    url=str(links.get("npm") or f"https://www.npmjs.com/package/{name}"),
                    repository_url=repository,
                    description=str(package.get("description") or ""),
                    version=version,
                    license=str(version_data.get("license") or detail.get("license") or "") or None,
                    updated_at=package.get("date"),
                    downloads=int(((entry.get("downloads") or {}).get("monthly") or (entry.get("downloads") or {}).get("weekly") or 0)) if isinstance(entry.get("downloads") or {}, dict) else None,
                    language="JavaScript",
                    dependency_count=dependency_count,
                    test_signals=(
                        ["npm test script", f"development dependencies={len(dev_dependencies)}"]
                        if isinstance(scripts, dict) and scripts.get("test") and isinstance(dev_dependencies, dict)
                        else []
                    ),
                    deprecated=bool(deprecation_reason),
                    deprecation_reason=deprecation_reason or None,
                    raw_relevance=float(score_data.get("final") or 0),
                    reuse_signals=["package metadata", "installable package"],
                    source_rank=len(candidates) + 1,
                )
            )
        receipt.returned = len(candidates)
        return candidates, receipt
    except DiscoverySourceError as exc:
        receipt.status = "failed"
        receipt.error = str(exc)
        return [], receipt


def search_crates(query: str, limit: int, client: DiscoveryHttpClient) -> tuple[list[Candidate], SourceReceipt]:
    query = plan_query(query).core_query
    endpoint = f"https://crates.io/api/v1/crates?{urlencode({'q': query, 'sort': 'relevance', 'per_page': limit, 'page': 1})}"
    receipt = SourceReceipt("crates", "ok", limit, endpoints=[endpoint], queries=[query])
    try:
        data, _ = client.get_json(endpoint)
        crates = data.get("crates") if isinstance(data, dict) else None
        if not isinstance(crates, list):
            raise DiscoverySourceError("crates.io response had no crates")
        candidates: list[Candidate] = []
        for item in crates[:limit]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("id") or item.get("name") or "")
            version = str(item.get("max_stable_version") or item.get("newest_version") or "") or None
            dependency_count = None
            if version:
                dependency_url = f"https://crates.io/api/v1/crates/{quote(name, safe='')}/{quote(version, safe='')}/dependencies"
                receipt.endpoints.append(dependency_url)
                try:
                    dependency_data, _ = client.get_json(dependency_url)
                    dependencies = dependency_data.get("dependencies") if isinstance(dependency_data, dict) else None
                    dependency_count = (
                        sum(
                            1
                            for dependency in dependencies
                            if isinstance(dependency, dict)
                            and dependency.get("kind") in {None, "normal"}
                            and not dependency.get("optional")
                        )
                        if isinstance(dependencies, list) and all(isinstance(dep, dict) for dep in dependencies)
                        else None
                    )
                    if dependency_count is None:
                        _record_partial(receipt, f"{name}: dependency response malformed; count unknown")
                except DiscoverySourceError as exc:
                    _record_partial(receipt, f"{name}: {exc}")
            candidates.append(
                Candidate(
                    source="crates",
                    name=name,
                    url=f"https://crates.io/crates/{name}",
                    repository_url=canonical_repository_url(item.get("repository")),
                    description=str(item.get("description") or ""),
                    version=version,
                    license=str(item.get("license") or "") or None,
                    updated_at=item.get("updated_at"),
                    published_at=item.get("created_at"),
                    downloads=int(item.get("downloads") or 0),
                    language="Rust",
                    dependency_count=dependency_count,
                    deprecated=bool(item.get("yanked")),
                    deprecation_reason="crate is yanked" if item.get("yanked") else None,
                    reuse_signals=["crate metadata", "installable package"],
                )
            )
        receipt.returned = len(candidates)
        return candidates, receipt
    except DiscoverySourceError as exc:
        receipt.status = "failed"
        receipt.error = str(exc)
        return [], receipt


def _hf_license(item: dict[str, Any]) -> str | None:
    card = item.get("cardData") or {}
    if isinstance(card, dict) and card.get("license"):
        return str(card["license"])
    for tag in item.get("tags") or []:
        if str(tag).startswith("license:"):
            return str(tag).split(":", 1)[1]
    return None


def search_huggingface(query: str, limit: int, client: DiscoveryHttpClient) -> tuple[list[Candidate], SourceReceipt]:
    query = plan_query(query).core_query
    receipt = SourceReceipt("huggingface", "ok", limit, queries=[query])
    candidates_by_kind: list[list[Candidate]] = []
    successful_kinds = 0
    per_kind = max(1, math.ceil(limit / 3))
    for kind, plural in (("model", "models"), ("dataset", "datasets"), ("space", "spaces")):
        kind_candidates: list[Candidate] = []
        endpoint = f"https://huggingface.co/api/{plural}?{urlencode({'search': query, 'limit': per_kind, 'full': 'true'})}"
        receipt.endpoints.append(endpoint)
        try:
            data, payload = client.get_json(endpoint, max_bytes=8_000_000)
        except DiscoverySourceError as exc:
            _record_partial(receipt, f"{kind}: {exc}")
            candidates_by_kind.append(kind_candidates)
            continue
        remaining = _rate_limit_remaining(payload.headers)
        if remaining is not None:
            receipt.rate_limit_remaining = (
                remaining
                if receipt.rate_limit_remaining is None
                else min(receipt.rate_limit_remaining, remaining)
            )
        if not isinstance(data, list):
            _record_partial(receipt, f"{kind}: response was not a list")
            candidates_by_kind.append(kind_candidates)
            continue
        successful_kinds += 1
        for position, item in enumerate(data[:per_kind]):
            if not isinstance(item, dict):
                _record_partial(receipt, f"{kind}: result was not an object")
                continue
            card = item.get("cardData")
            tags_data = item.get("tags")
            invalid = (
                not isinstance(item.get("id"), str) or not item.get("id")
                or (card is not None and not isinstance(card, dict))
                or (tags_data is not None and (
                    not isinstance(tags_data, list) or not all(isinstance(tag, str) for tag in tags_data)
                ))
                or any(item.get(field) is not None and type(item[field]) is not int for field in ("downloads", "likes"))
                or (item.get("gated") is not None and not isinstance(item["gated"], (bool, str)))
            )
            if invalid:
                _record_partial(receipt, f"{kind}: malformed result fields at rank {position + 1}")
                continue
            if item.get("private"):
                receipt.warnings.append(f"{kind}: filtered private result")
                continue
            identifier = str(item.get("id") or "")
            tags = [str(value) for value in tags_data or []]
            kind_candidates.append(
                Candidate(
                    source="huggingface",
                    name=identifier,
                    url=f"https://huggingface.co/{'datasets/' if kind == 'dataset' else 'spaces/' if kind == 'space' else ''}{identifier}",
                    repository_url=None,
                    description=str((card if isinstance(card, dict) else {}).get("summary") or item.get("pipeline_tag") or ""),
                    license=_hf_license(item),
                    updated_at=item.get("lastModified") or item.get("last_modified"),
                    downloads=int(item.get("downloads") or 0),
                    stars=int(item.get("likes") or 0),
                    language=str(item.get("library_name") or "") or None,
                    topics=tags + [kind],
                    reuse_signals=[f"Hugging Face {kind}", "downloadable artifact"],
                    aliases=[f"huggingface:{kind}"],
                    raw_relevance=round(1.0 / (position + 1), 6),
                    gated=item.get("gated") not in {None, False, "false"},
                    disabled=bool(item.get("disabled")),
                )
            )
        candidates_by_kind.append(kind_candidates)
    candidates = [
        group[index]
        for index in range(per_kind)
        for group in candidates_by_kind
        if index < len(group)
    ][:limit]
    receipt.returned = len(candidates)
    if successful_kinds == 0:
        receipt.status = "failed"
        receipt.error = f"all Hugging Face endpoints failed: {receipt.error or 'invalid responses'}"
    return candidates, receipt


def enrich_osv(candidate: Candidate, client: DiscoveryHttpClient) -> str | None:
    ecosystem_map = {"pypi": "PyPI", "npm": "npm", "crates": "crates.io"}
    ecosystem = ecosystem_map.get(candidate.source)
    if not ecosystem or not candidate.version:
        return "OSV does not have an exact package-version query for this candidate"
    body = {"package": {"ecosystem": ecosystem, "name": candidate.name}, "version": candidate.version}
    try:
        data, _ = client.post_json(_OSV_API, body)
    except DiscoverySourceError as exc:
        return str(exc)
    if not isinstance(data, dict):
        return "OSV response was not an object"
    vulnerabilities = data.get("vulns")
    if vulnerabilities is not None and not isinstance(vulnerabilities, list):
        return "OSV vulnerabilities field was not a list"
    candidate.vulnerabilities_checked = True
    candidate.vulnerabilities = sorted(
        str(item.get("id")) for item in (vulnerabilities or []) if isinstance(item, dict) and item.get("id")
    )
    candidate.vulnerability_evidence = sorted(
        (
            {
                "id": str(item.get("id")),
                "summary": str(item.get("summary") or ""),
                "modified": item.get("modified"),
                "aliases": sorted(str(value) for value in item.get("aliases") or []),
                "severity": item.get("severity") or [],
                "database_specific_severity": (
                    item.get("database_specific") or {}
                ).get("severity")
                if isinstance(item.get("database_specific") or {}, dict)
                else None,
            }
            for item in (vulnerabilities or [])
            if isinstance(item, dict) and item.get("id")
        ),
        key=lambda item: item["id"],
    )
    return None


PROVIDERS = {
    "github": search_github,
    "npm": search_npm,
    "crates": search_crates,
    "huggingface": search_huggingface,
}
