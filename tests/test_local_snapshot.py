"""Offline regressions for working-input identity; never execute candidate code."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from brief2ship import discovery_inspection as inspection
from brief2ship.discovery_models import InspectionResult


class LocalSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="brief2ship-snapshot-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "project"
        self.root.mkdir()
        (self.root / "pyproject.toml").write_text('[project]\nname="fixture"\ndependencies=[]\n')
        (self.root / "README.md").write_text("retry backoff\n")
        (self.root / "module.py").write_text("VALUE = 1\n")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull,
             "--git-dir", str(self.root / ".git"), "--work-tree", str(self.root), *args], cwd=self.root,
            env={**inspection._clone_environment(self.temporary.name),
                 "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        ).stdout

    def initialize_git(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "fixture")

    def inspect(self):
        return inspection.inspect_tree(self.root, self.root.as_uri())

    def test_nullable_fields_are_serialized(self):
        receipt = asdict(InspectionResult(repository_url="file:///fixture"))
        self.assertIsNone(receipt["snapshot_sha256"])
        self.assertIsNone(receipt["worktree_dirty"])

    def test_non_git_content_and_paths_are_bound(self):
        first = self.inspect()
        assert first.snapshot_sha256 is not None
        self.assertRegex(first.snapshot_sha256, r"^[0-9a-f]{64}$")
        self.assertIsNone(first.commit)
        self.assertIsNone(first.worktree_dirty)
        self.assertEqual(first.snapshot_sha256, self.inspect().snapshot_sha256)
        (self.root / "module.py").write_text("VALUE = 2\n")
        second = self.inspect()
        self.assertNotEqual(first.snapshot_sha256, second.snapshot_sha256)
        (self.root / "module.py").rename(self.root / "renamed.py")
        self.assertNotEqual(second.snapshot_sha256, self.inspect().snapshot_sha256)

    def test_relocation_and_timestamp_changes_preserve_snapshot(self):
        first = self.inspect()
        os.utime(self.root / "module.py", (1_000_000, 1_000_000))
        self.assertEqual(first.snapshot_sha256, self.inspect().snapshot_sha256)
        relocated = Path(self.temporary.name) / "relocated"
        shutil.copytree(self.root, relocated)
        result = inspection.inspect_tree(relocated, relocated.as_uri())
        self.assertEqual(first.snapshot_sha256, result.snapshot_sha256)

    def test_clean_staged_and_unstaged_inputs_at_same_head(self):
        self.initialize_git()
        clean = self.inspect()
        self.assertFalse(clean.worktree_dirty)
        self.assertEqual(clean.snapshot_sha256, self.inspect().snapshot_sha256)
        (self.root / "module.py").write_text("VALUE = 2\n")
        unstaged = self.inspect()
        self.assertTrue(unstaged.worktree_dirty)
        self.assertEqual(clean.commit, unstaged.commit)
        self.assertNotEqual(clean.snapshot_sha256, unstaged.snapshot_sha256)
        self.git("add", "module.py")
        staged = self.inspect()
        self.assertTrue(staged.worktree_dirty)
        self.assertEqual(clean.commit, staged.commit)
        self.assertEqual(unstaged.snapshot_sha256, staged.snapshot_sha256)
        # An index-only change is dirty, but does not change inspected bytes.
        (self.root / "module.py").write_text("VALUE = 1\n")
        index_only = self.inspect()
        self.assertTrue(index_only.worktree_dirty)
        self.assertEqual(clean.snapshot_sha256, index_only.snapshot_sha256)

    def test_untracked_requirements_changes_evidence_and_identity(self):
        self.initialize_git()
        before = self.inspect()
        self.assertEqual(0, before.dependency_count)
        (self.root / "requirements.txt").write_text("requests>=2\n")
        after = self.inspect()
        self.assertEqual(before.commit, after.commit)
        self.assertEqual(1, after.dependency_count)
        self.assertTrue(after.worktree_dirty)
        self.assertNotEqual(before.snapshot_sha256, after.snapshot_sha256)

    def test_ignored_but_inspected_file_changes_snapshot(self):
        (self.root / ".gitignore").write_text("requirements.txt\n")
        self.initialize_git()
        before = self.inspect()
        (self.root / "requirements.txt").write_text("requests>=2\n")
        after = self.inspect()
        self.assertEqual(1, after.dependency_count)
        self.assertFalse(after.worktree_dirty)
        self.assertNotEqual(before.snapshot_sha256, after.snapshot_sha256)

    def test_no_parent_repository_head_inheritance(self):
        self.initialize_git()
        subdirectory = self.root / "nested"
        subdirectory.mkdir()
        (subdirectory / "package.json").write_text("{}")
        result = inspection.inspect_tree(subdirectory, subdirectory.as_uri())
        self.assertIsNone(result.commit)
        self.assertIsNone(result.worktree_dirty)
        self.assertIsNotNone(result.snapshot_sha256)

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks")
    def test_symlink_files_and_directories_are_not_inspected(self):
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        (outside / "requirements.txt").write_text("secret-runtime>=1\n")
        (self.root / "requirements.txt").symlink_to(outside / "requirements.txt")
        (self.root / "nested").symlink_to(outside, target_is_directory=True)
        before = self.inspect()
        self.assertEqual(0, before.dependency_count)
        self.assertNotIn("requirements.txt", before.manifest_files)
        (outside / "requirements.txt").write_text("another-secret>=2\n")
        self.assertEqual(before.snapshot_sha256, self.inspect().snapshot_sha256)

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks")
    def test_symlink_root_and_ancestor_cannot_produce_pin(self):
        link = Path(self.temporary.name) / "linked"
        link.symlink_to(self.root, target_is_directory=True)
        result = inspection.inspect_tree(link, link.as_uri())
        self.assertIsNone(result.snapshot_sha256)
        nested = self.root / "nested"
        nested.mkdir()
        (nested / "package.json").write_text("{}")
        result = inspection.inspect_tree(link / "nested", link.as_uri())
        self.assertIsNone(result.snapshot_sha256)
        self.assertEqual([], result.manifest_files)

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks")
    def test_symlink_git_metadata_is_not_used(self):
        self.initialize_git()
        metadata = Path(self.temporary.name) / "metadata"
        (self.root / ".git").rename(metadata)
        (self.root / ".git").symlink_to(metadata, target_is_directory=True)
        with patch.object(inspection, "_git_read", side_effect=AssertionError("Git must not run")):
            result = self.inspect()
        self.assertIsNone(result.commit)
        self.assertIsNone(result.worktree_dirty)
        self.assertIsNotNone(result.snapshot_sha256)

    def test_caps_and_unreadable_files_leave_snapshot_unpinned(self):
        for constant, limit in (("_MAX_FILES", 1), ("_MAX_SNAPSHOT_BYTES", 1),
                                ("_MAX_ENTRIES_PER_DIRECTORY", 1)):
            with self.subTest(constant=constant), patch.object(inspection, constant, limit):
                result = self.inspect()
                self.assertIsNone(result.snapshot_sha256)
                self.assertIsNone(result.worktree_dirty)
                self.assertEqual("partial", result.status)
                self.assertTrue(any("unknown/unpinned" in value for value in result.warnings))
        original = inspection._open_nofollow

        def unreadable(path, **kwargs):
            if path.name == "module.py":
                raise PermissionError("fixture")
            return original(path, **kwargs)

        with patch.object(inspection, "_open_nofollow", side_effect=unreadable):
            self.assertIsNone(self.inspect().snapshot_sha256)

    def test_manifest_parse_and_digest_use_one_read(self):
        original = inspection._InspectionSnapshot.read
        calls = []

        def mutate_after_read(snapshot, path):
            text = original(snapshot, path)
            calls.append(path)
            if path.name == "pyproject.toml":
                path.write_text('[project]\ndependencies=["changed"]\n')
            return text

        with patch.object(inspection._InspectionSnapshot, "read", new=mutate_after_read):
            result = self.inspect()
        self.assertEqual(0, result.dependency_count)
        self.assertEqual(1, calls.count(self.root / "pyproject.toml"))
        self.assertIsNone(result.snapshot_sha256)

    def test_git_errors_do_not_invent_clean_state_or_remove_content_pin(self):
        self.initialize_git()
        with patch.object(inspection, "_git_read", return_value=None):
            result = self.inspect()
        self.assertIsNone(result.commit)
        self.assertIsNone(result.worktree_dirty)
        self.assertIsNotNone(result.snapshot_sha256)

    def test_git_output_is_bounded(self):
        self.initialize_git()
        with patch.object(inspection, "_MAX_GIT_OUTPUT_BYTES", 8):
            result = self.inspect()
        self.assertIsNone(result.commit)
        self.assertIsNone(result.worktree_dirty)
        self.assertIsNotNone(result.snapshot_sha256)

    def test_candidate_code_and_git_filters_are_never_executed(self):
        marker = Path(self.temporary.name) / "must-not-exist"
        (self.root / "setup.py").write_text(f"open({str(marker)!r}, 'w').write('executed')\n")
        self.initialize_git()
        # Set filters only after fixture creation: git add itself would invoke them.
        (self.root / ".gitattributes").write_text("* filter=fixture\n")
        command = f"touch '{marker}'; cat"
        self.git("config", "filter.fixture.clean", command)
        self.git("config", "filter.fixture.smudge", command)
        self.git("config", "filter.fixture.process", command)
        self.git("config", "core.fsmonitor", command)
        (self.root / "module.py").write_text("VALUE = 2\n")
        result = self.inspect()
        self.assertIsNotNone(result.snapshot_sha256)
        self.assertTrue(result.worktree_dirty)
        self.assertFalse(marker.exists())

    def test_skipped_directory_is_not_part_of_inspected_snapshot(self):
        ignored = self.root / "node_modules"
        ignored.mkdir()
        (ignored / "requirements.txt").write_text("ignored>=1\n")
        first = self.inspect()
        (ignored / "requirements.txt").write_text("ignored>=2\n")
        self.assertEqual(first.snapshot_sha256, self.inspect().snapshot_sha256)
        self.assertEqual(0, first.dependency_count)


    def test_large_binary_is_streamed_beyond_the_text_cap(self):
        binary = self.root / "demo.gif"
        binary.write_bytes(b"GIF89a" + b"\xff\x00" * (inspection._MAX_READ_BYTES // 2))
        before = self.inspect()
        self.assertIsNotNone(before.snapshot_sha256)
        self.assertEqual(0, before.dependency_count)
        with binary.open("r+b") as handle:
            handle.seek(-1, os.SEEK_END)
            handle.write(b"\x01")
        self.assertNotEqual(before.snapshot_sha256, self.inspect().snapshot_sha256)

    def test_small_text_cap_does_not_disable_binary_identity(self):
        with patch.object(inspection, "_MAX_READ_BYTES", 1):
            before = self.inspect()
            self.assertIsNotNone(before.snapshot_sha256)
            self.assertIsNone(before.dependency_count)
            (self.root / "module.py").write_text("VALUE = 2\n")
            self.assertNotEqual(before.snapshot_sha256, self.inspect().snapshot_sha256)

    def test_portable_signature_fallback_pins_ordinary_files(self):
        expected = self.inspect()
        with patch.object(inspection, "_SCANDIR_SUPPORTS_FD", False), patch.object(
            inspection.os, "supports_dir_fd", set(),
        ):
            observed = self.inspect()
            self.assertEqual(expected.snapshot_sha256, observed.snapshot_sha256)
            (self.root / "module.py").write_text("VALUE = 2\n")
            self.assertNotEqual(observed.snapshot_sha256, self.inspect().snapshot_sha256)

    def test_portable_fallback_rejects_reparse_ancestors(self):
        original = os.lstat

        def reparse(path):
            observed = original(path)
            if Path(path) == self.root:
                return SimpleNamespace(st_mode=observed.st_mode, st_file_attributes=0x400)
            return observed

        with patch.object(inspection.os, "lstat", side_effect=reparse):
            with self.assertRaisesRegex(OSError, "reparse"):
                inspection._checked_lstat(self.root / "module.py")

    def test_deleted_tracked_file_is_dirty_and_changes_snapshot(self):
        self.initialize_git()
        before = self.inspect()
        (self.root / "module.py").unlink()
        after = self.inspect()
        self.assertTrue(after.worktree_dirty)
        self.assertEqual(before.commit, after.commit)
        self.assertNotEqual(before.snapshot_sha256, after.snapshot_sha256)

    def test_head_or_index_change_during_inspection_is_unknown(self):
        self.initialize_git()
        original = inspection._git_read
        observations = 0

        def changing_head(root, arguments):
            nonlocal observations
            if arguments[0] == "rev-parse":
                observations += 1
                if observations > 1:
                    return b"f" * 40 + b"\n"
            return original(root, arguments)

        with patch.object(inspection, "_git_read", side_effect=changing_head):
            result = self.inspect()
        self.assertIsNone(result.commit)
        self.assertIsNone(result.worktree_dirty)
        self.assertIsNotNone(result.snapshot_sha256)

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks")
    def test_symlinked_git_head_is_not_followed(self):
        self.initialize_git()
        outside = Path(self.temporary.name) / "external-head"
        (self.root / ".git" / "HEAD").rename(outside)
        (self.root / ".git" / "HEAD").symlink_to(outside)
        with patch.object(inspection, "_git_read", side_effect=AssertionError("Git must not run")):
            result = self.inspect()
        self.assertIsNone(result.commit)
        self.assertIsNotNone(result.snapshot_sha256)

    def test_git_external_config_include_is_not_read(self):
        self.initialize_git()
        with (self.root / ".git" / "config").open("a") as handle:
            handle.write('\n[include]\npath = /must-not-read\n')
        with patch.object(inspection, "_git_read", side_effect=AssertionError("Git must not run")):
            result = self.inspect()
        self.assertIsNone(result.commit)
        self.assertIsNotNone(result.snapshot_sha256)


    def test_candidate_git_executable_is_not_used(self):
        self.initialize_git()
        fake_git = self.root / ("git.exe" if os.name == "nt" else "git")
        fake_git.write_bytes(b"candidate executable must not run")
        fake_git.chmod(0o755)
        original = subprocess.Popen
        commands = []

        def record_command(command, **kwargs):
            commands.append(command)
            self.assertTrue(Path(command[0]).is_absolute())
            self.assertFalse(Path(command[0]).resolve().is_relative_to(self.root.resolve()))
            return original(command, **kwargs)

        with patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"]}), patch.object(
            inspection.subprocess, "Popen", side_effect=record_command,
        ):
            result = self.inspect()
        self.assertTrue(commands)
        self.assertIsNotNone(result.commit)
        self.assertIsNotNone(result.snapshot_sha256)


if __name__ == "__main__":
    unittest.main()
