from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from brief2ship.discovery import discover, PROVIDERS
from brief2ship.discovery_models import DiscoveryConfig, SourceReceipt, Candidate


class FastDiscovery(TestCase):
    def test_parallel_order_and_public_cache(self):
        gate = Barrier(2, timeout=3)

        def provider(name):
            def fetch(query, limit, client):
                gate.wait()
                return [
                    Candidate(name, "audit", "https://example.org/" + name)
                ], SourceReceipt(name, "ok", limit, 1)

            return fetch

        cfg = DiscoveryConfig(sources=("github", "npm"), per_source=1)
        with (
            TemporaryDirectory() as tmp,
            patch("brief2ship.discovery.enrich_osv", return_value=None) as enrich,
        ):
            root = Path(tmp)

            def run(n):
                return discover(
                    "audit",
                    cfg,
                    output_dir=root / str(n),
                    observation_cache=root / "cache",
                )

            with patch.dict(PROVIDERS, {s: provider(s) for s in cfg.sources}):
                cold = run(1)
            self.assertEqual([s.source for s in cold.sources], list(cfg.sources))
            with patch.dict(
                PROVIDERS,
                dict.fromkeys(cfg.sources, lambda *_: self.fail("cache miss")),
            ):
                warm = run(2)
            self.assertEqual(
                cold.config["source_observed_at"], warm.config["source_observed_at"]
            )
            self.assertEqual(cold.evaluated_candidates, warm.evaluated_candidates)
            self.assertEqual(enrich.call_count, 4)

    def test_failure_not_cached(self):
        cfg = DiscoveryConfig(sources=("npm",))
        with (
            TemporaryDirectory() as tmp,
            patch.dict(
                PROVIDERS,
                {
                    "npm": lambda *_: (
                        [],
                        SourceReceipt("npm", "failed", 10, error="failed"),
                    )
                },
            ),
        ):
            root = Path(tmp)
            result = discover(
                "audit", cfg, output_dir=root / "a", observation_cache=root / "cache"
            )
            self.assertIsNone(result.selected_candidate_id)
            self.assertFalse(list((root / "cache").rglob("checkpoint.json")))

    def test_refresh_and_isolation(self):
        from dataclasses import replace

        cfg = DiscoveryConfig(sources=("npm",), per_source=1, inspect_top=0)
        calls = []

        def fetch(query, limit, client):
            calls.append(query)
            return [
                Candidate("npm", query, "https://example.org/" + query)
            ], SourceReceipt("npm", "ok", limit, 1)

        with (
            TemporaryDirectory() as tmp,
            patch.dict(PROVIDERS, {"npm": fetch}),
            patch("brief2ship.discovery.enrich_osv", return_value=None),
        ):
            root = Path(tmp)
            for i, (query, config) in enumerate(
                [
                    ("audit", cfg),
                    ("audit", cfg),
                    ("audit", replace(cfg, refresh_cache=True)),
                    ("audit", replace(cfg, github_token="test")),
                    ("other", cfg),
                ]
            ):
                discover(
                    query,
                    config,
                    output_dir=root / str(i),
                    observation_cache=root / "cache",
                )
            self.assertEqual(["audit", "audit", "audit", "other"], calls)
