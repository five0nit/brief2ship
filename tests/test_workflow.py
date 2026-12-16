import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout, redirect_stderr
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
        import struct, zlib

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
