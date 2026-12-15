"""End-to-end identity checks for local discovery, not just the ranking key."""
from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from brief2ship.discovery import deduplicate_candidates, discover
from brief2ship.discovery_models import Candidate, DiscoveryConfig
from brief2ship.discovery_render import summary_payload


class CheckoutIdentityTests(unittest.TestCase):
    def test_case_distinct_siblings_survive_in_both_orders(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            upper, lower = base / "Tool", base / "tool"
            upper.mkdir()
            if lower.exists():
                self.skipTest("case-insensitive filesystem")
            lower.mkdir()
            for directory in (upper, lower):
                (directory / "pyproject.toml").write_text('[project]\nname="tool"\ndependencies=[]\n', encoding="utf-8")
                (directory / "LICENSE").write_bytes((Path(__file__).resolve().parents[1] / "LICENSE").read_bytes())
            (lower / "requirements.txt").write_text("packaging\n", encoding="utf-8")
            identities = []
            for index, roots in enumerate(((upper, lower), (lower, upper))):
                config = DiscoveryConfig(sources=("local",), local_roots=tuple(map(str, roots)),
                                         per_source=4, limit=4, inspect_top=2)
                result = discover("tool dependency-free", config, output_dir=base / str(index))
                self.assertEqual(2, result.sources[0].returned)
                self.assertEqual(2, len(result.evaluated_candidates))
                candidates = {item.url: item for item in result.evaluated_candidates}
                self.assertEqual(1, candidates[lower.as_uri()].dependency_count)
                self.assertEqual("reject", candidates[lower.as_uri()].recommendation)
                self.assertEqual("review-required", candidates[upper.as_uri()].recommendation_status)
                self.assertIsNone(result.selected_candidate_id)
                self.assertEqual("inconclusive", result.overall_recommendation)
                self.assertIn("license", summary_payload(result, base)["next_action"])
                ids = {item.canonical_id for item in candidates.values()}
                self.assertEqual(2, len(ids))
                for item in candidates.values():
                    assert item.inspection and item.inspection.snapshot_sha256 and item.canonical_id
                    self.assertIn(item.url, item.canonical_id)
                    self.assertIn(item.inspection.snapshot_sha256, item.canonical_id)
                identities.append(ids)
            self.assertEqual(*identities)

    def test_shared_origin_is_not_a_filesystem_alias_or_package_evidence(self):
        origin = "https://github.com/example/tool"
        local = Candidate("local", "tool", "file:///checkout/a", repository_url=origin,
                          local_path="/checkout/a", license="MIT")
        other = replace(local, local_path="/checkout/b", url="file:///checkout/b")
        package = Candidate("pypi", "tool", "https://pypi.org/project/tool/", repository_url=origin)
        remote = Candidate("github", "example/tool", origin, repository_url=origin, stars=10)
        for inputs in ([local, other, package, remote], [remote, other, package, local]):
            result = deduplicate_candidates(inputs)
            self.assertEqual(3, len(result))
            dist = next(item for item in result if item.source == "pypi")
            self.assertIsNone(dist.local_path)
            self.assertEqual(10, dist.stars)
            self.assertIsNone(dist.license)
        self.assertEqual(2, len(deduplicate_candidates([remote, local])))

    def test_actual_directory_aliases_collapse(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "child").mkdir()
            candidate = Candidate("local", "tool", root.as_uri(), local_path=str(root))
            alias = replace(candidate, local_path=str(root / "child" / ".."))
            self.assertEqual(1, len(deduplicate_candidates([candidate, alias])))
