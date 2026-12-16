import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from brief2ship.cli import main


class Workflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "brief2ship.json"
        self.artifact = self.root / "result.txt"
        self.proof = self.root / "test.log"
        self.artifact.write_text("result")
        self.proof.write_text("tested output")

    def call(self, *args, code=0):
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(buf):
            result = main([*map(str, args), "--project", str(self.project)])
        self.assertEqual(code, result, buf.getvalue())
        return buf.getvalue()

    def data(self):
        return json.loads(self.project.read_text(encoding="utf8"))

    def test_brief(self):
        with patch("socket.create_connection", side_effect=AssertionError):
            text = self.call("start", "Help follow up outstanding electrical quotes")
        self.assertIn("Where", text)
        self.assertEqual(text.count("?"), 1)
        self.assertEqual(self.data()["kind"], "dashboard")
        self.call("start", "replace", code=4)
        self.assertIn("quotes", self.data()["request"])

    def test_risk_floor(self):
        self.call("start", "Simple payment app with login", "--mode", "quick")
        self.assertEqual(self.data()["mode"], "comprehensive")
        self.assertIn("risk", self.data()["checks"])

    def test_tool_and_api(self):
        self.call(
            "start",
            "Automate invoice exports",
            "--need",
            "list invoices",
            "--need",
            "export csv",
        )
        api = self.root / "api.json"
        api.write_text(
            json.dumps(
                {
                    "openapi": "3.0.0",
                    "paths": {"/invoices": {"get": {"summary": "List invoices"}}},
                }
            )
        )
        self.call("solve", "--api", api, "--owned", "Sheets=export csv")
        self.assertEqual(self.data()["solution"]["route"], "combine")
        self.call("solve", "--owned", "ERP=list invoices,export csv")
        self.assertEqual(self.data()["solution"]["route"], "no-build")
        self.call("solve", "--owned", "ERP=export csv")
        self.assertEqual(self.data()["solution"]["missing"], ["list invoices"])

    def test_verify_and_ship(self):
        self.call("start", "Simple script to sort names")
        self.assertEqual(self.data()["mode"], "quick")
        out = self.root / "delivery.zip"
        ship = ["ship", "--output", out, "--instructions", "Read result.txt"]
        self.call(*ship, code=5)
        self.assertFalse(out.exists())
        verify = ["verify", "--artifact", self.artifact]
        for key in self.data()["checks"]:
            verify.extend(["--pass", f"{key}={self.proof}"])
        self.call(*verify)
        self.call(*ship)
        with zipfile.ZipFile(out) as z:
            self.assertIsNone(z.testzip())
            self.assertIn("START-HERE.md", z.namelist())
            self.assertNotIn("test.log", str(z.namelist()))
            self.assertNotIn(str(self.root), z.read("START-HERE.md").decode())
        out.unlink()
        self.proof.write_text("changed")
        self.call(*ship, code=5)
        self.call(*verify)
        self.artifact.write_text("different")
        self.call(*ship, code=5)

    def test_invalid_visual(self):
        self.call("start", "Create a website")
        self.call(
            "verify",
            "--artifact",
            self.artifact,
            "--pass",
            f"mobile={self.proof}",
            "--review",
            "Tested phone",
            code=4,
        )

    def test_pass_limit(self):
        self.call("start", "simple script")
        args = ["verify", "--artifact", self.artifact, "--fail", "outcome=wrong order"]
        for _ in range(3):
            self.call(*args, code=5)
        self.assertIn("reassess", self.call("status").lower())
        self.call(*args, code=4)

    def test_answer_and_malformed(self):
        self.call("start", "Follow up overdue quotes")
        self.call("answer", "CRM with personal data")
        self.assertIsNone(self.data()["question"])
        self.assertEqual("comprehensive", self.data()["mode"])
        self.assertIn("personal data", self.call("status"))
        self.call("answer", "duplicate", code=4)
        corrupt = self.data()
        del corrupt["discovery_plan"]
        self.project.write_text(json.dumps(corrupt))
        self.call("status", code=4)

    def test_pattern_and_native(self):
        self.call(
            "start",
            "simple script",
            "--design",
            "Short usage first",
            "--reference",
            "secret",
        )
        old = self.project
        self.project = self.root / "other.json"
        self.call("start", "Archive", "--pattern", old, "--need", "create zip")
        self.assertEqual(self.data()["design"], "Short usage first")
        self.assertNotIn("secret", self.project.read_text())
        with patch(
            "shutil.which",
            side_effect=lambda name: "/bin/zip" if name == "zip" else None,
        ):
            self.call("solve", "--native")
        self.assertEqual("no-build", self.data()["solution"]["route"])
        self.call("solve", "--receipt", old)
        self.assertEqual("investigate", self.data()["solution"]["route"])

    def test_visual_evidence(self):
        import struct
        import zlib

        def chunk(tag, payload):
            return (
                struct.pack(">I", len(payload))
                + tag
                + payload
                + struct.pack(">I", zlib.crc32(tag + payload))
            )

        def png(width):
            header = struct.pack(">IIBBBBB", width, 300, 8, 0, 0, 0, 0)
            return (
                b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", header)
                + chunk(b"IDAT", zlib.compress(bytes((width + 1) * 300)))
                + chunk(b"IEND", b"")
            )

        self.call("start", "Create a website")
        args = ["verify", "--artifact", self.artifact]
        for key in self.data()["checks"]:
            path = self.proof
            if key in ("mobile", "desktop"):
                path = self.root / key
                path.write_bytes(png(360 if key == "mobile" else 1280))
            args += ["--pass", f"{key}={path}"]
        self.call(*args, code=4)
        args += ["--review", "Layout checked in both views"]
        self.call(*args)
        self.assertIn("Ready to package", self.call("status"))
        (self.root / "mobile").write_bytes(png(1024))
        self.call(*args, code=4)
        self.assertIn("Stale", self.call("status"))
        (self.root / "mobile").write_bytes(png(360)[:-1])
        self.call(*args, code=4)

    def nonvisual_review(self):
        args = ["verify", "--artifact", self.artifact]
        for key in self.data()["checks"]:
            if key not in ("mobile", "desktop", "pages"):
                args += ["--pass", f"{key}={self.proof}"]
        return args

    def test_dashboard_equivalence(self):
        task = "Open a dashboard and filter overdue quotes"
        for via in ("direct", "answer", "outcome", "need"):
            with self.subTest(via=via):
                self.project = self.root / (via + ".json")
                if via == "direct":
                    self.call("start", task)
                elif via == "answer":
                    self.call("start", "Help my team")
                    self.call("answer", task)
                else:
                    self.call("start", "Help my team", "--" + via, task)
                self.assertEqual(self.data()["kind"], "dashboard")
                self.assertIn("npm", self.data()["discovery_plan"]["sources"])
                if self.data()["question"]:
                    self.call("answer", "CRM")
                self.assertTrue(
                    {"data", "filters", "mobile", "desktop"}
                    <= self.data()["checks"].keys()
                )
                self.assertIn(
                    "mobile [missing evidence]",
                    self.call(*self.nonvisual_review(), code=5),
                )
                out = self.root / "demo.zip"
                self.call("ship", "--output", out, "--instructions", "Review", code=5)
                self.assertFalse(out.exists())

    def test_open_question_blocks_delivery(self):
        self.call("start", "Help my team")
        self.call("solve", "--owned", "ERP=help", code=5)
        self.assertIn("answer", self.call(*self.nonvisual_review(), code=5))
        self.assertFalse(self.data()["verification"])
        self.assertEqual(self.data()["attempts"], 0)
        self.assertNotIn("Ready to package", self.call("status"))
        out = self.root / "demo.zip"
        self.call("ship", "--output", out, "--instructions", "Review", code=5)
        self.assertFalse(out.exists())
        self.call("answer", "Sort author names with a script")
        self.assertEqual(self.data()["mode"], "quick")
        self.call(*self.nonvisual_review())
        self.call("ship", "--output", out, "--instructions", "Review")

    def test_quote_source_is_not_a_task_answer(self):
        self.call("start", "Follow up outstanding quotes")
        self.call(*self.nonvisual_review(), code=5)
        self.assertEqual(self.data()["attempts"], 0)
        self.call("answer", "Billing system")
        self.assertIn("mobile", self.data()["checks"])
        self.assertEqual(self.data()["mode"], "comprehensive")
        self.assertIsNone(self.data()["question"])
        self.assertIn("constraint1", self.data()["checks"])

    def test_explicit_scope_beats_template(self):
        total = "Show only the total count"
        self.call(
            "start",
            "Count outstanding quotes from CSV",
            "--outcome",
            total,
            "--constraint",
            "Do not show customer contact details",
        )
        p = self.data()
        self.assertEqual(p["scope"]["essential"], [total])
        self.assertNotIn("mobile", p["checks"])
        self.assertIn("constraint1", p["checks"])
        self.assertNotIn("Show customer contact details", p["checks"].values())
        for tool in (
            "CRM=List outstanding quotes,Show customer contact details,Flag follow-ups due",
            "CRM=" + total + ",Show customer contact details",
        ):
            self.call("solve", "--owned", tool)
            self.assertEqual(self.data()["solution"]["route"], "investigate")
        self.call(
            "solve",
            "--owned",
            "CRM=" + total,
            "--owned",
            "CRM=Show customer contact details",
        )
        self.assertEqual(self.data()["solution"]["route"], "investigate")
        self.call("solve", "--owned", "Counter=" + total)
        self.assertEqual(self.data()["solution"]["route"], "no-build")

    def test_constraints_and_outcome_with_explicit_needs(self):
        self.call(
            "start",
            "Export",
            "--need",
            "Show contacts",
            "--constraint",
            "Never show contacts",
            code=4,
        )
        self.assertFalse(self.project.exists())
        self.call(
            "start", "Export", "--need", "List invoices", "--outcome", "Export CSV"
        )
        self.call("solve", "--owned", "ERP=List invoices")
        self.assertEqual(self.data()["solution"]["missing"], ["Export CSV"])

    def test_risk_fields(self):
        for i, phrase in enumerate(
            (
                "Include login and checkout",
                "sign-in",
                "sign in",
                "authorization",
                "authentication",
            )
        ):
            with self.subTest(phrase=phrase):
                self.project = self.root / f"risk{i}.json"
                self.call(
                    "start", "Small website", "--mode", "quick", "--design", phrase
                )
                self.assertTrue({"risk", "rollback"} <= self.data()["checks"].keys())
        self.project = self.root / "names.json"
        self.call("start", "Sort author names with a script")
        self.assertEqual(self.data()["mode"], "quick")

    def test_risk_after_answer(self):
        self.call("start", "Help my team", "--mode", "quick")
        self.call("answer", "Script for sign-in")
        self.assertEqual(self.data()["mode"], "comprehensive")
        self.assertIn("rollback", self.data()["checks"])

    def test_merged_tool(self):
        self.call(
            "start",
            "Automate invoice exports",
            "--need",
            "list invoices",
            "--need",
            "export csv",
        )
        self.call("solve", "--owned", "ERP=list invoices", "--owned", "ERP=export csv")
        s = self.data()["solution"]
        self.assertEqual(s["route"], "no-build")
        self.assertEqual([c["name"] for c in s["components"]], ["ERP"])
        self.assertEqual(s["components"][0]["covers"], ["list invoices", "export csv"])

    def test_redundant_tool(self):
        needs = [arg for n in "abcdef" for arg in ("--need", n)]
        self.call("start", "Automate exports", *needs)
        self.call(
            "solve", "--owned", "A=a,b,c,d", "--owned", "B=a,b,e", "--owned", "C=c,d,f"
        )
        s = self.data()["solution"]
        self.assertEqual([c["name"] for c in s["components"]], ["B", "C"])
        self.assertEqual(s["missing"], [])

    def test_stale_contract_fails_closed(self):
        self.call("start", "Help my team")
        p = self.data()
        for change in (
            {"question": None},
            {"schema": "brief2ship-project-v1"},
            {"scope": {"essential": []}},
        ):
            with self.subTest(change=change):
                self.project.write_text(json.dumps({**p, **change}))
                self.call("status", code=4)

    def test_solution_change_requires_fresh_evidence(self):
        self.call("start", "Sort names with a script")
        self.call(*self.nonvisual_review())
        self.call("solve", "--owned", "Sorter=Sort names with a script")
        self.assertFalse(self.data()["verification"])
        self.call(
            "ship",
            "--output",
            self.root / "stale.zip",
            "--instructions",
            "Review",
            code=5,
        )
        self.assertFalse((self.root / "stale.zip").exists())
