"""Bounded repository cloning, static inspection, and sandboxed test execution."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from .discovery_http import DiscoveryHttpClient, DiscoverySourceError
from .discovery_licenses import read_license_evidence
from .discovery_models import Candidate, InspectionResult, TestReceipt
from .discovery_providers import canonical_repository_url

_MANIFEST_NAMES = {
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "requirements.txt",
    "package.json",
    "cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
}
_SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".rs", ".go", ".java", ".kt"}
_SKIP_DIRS = {".git", "node_modules", "vendor", "dist", "build", ".venv", "venv", "__pycache__"}
_MAX_FILES = 20_000
_MAX_REPOSITORY_KB = 250_000
_MAX_READ_BYTES = 2_000_000
_MAX_DISK_FILES = 100_000
_MAX_ENTRIES_PER_DIRECTORY = 10_000
_MAX_INSPECTION_DIRECTORIES = 20_000
_MAX_INSPECTION_DEPTH = 32
_MAX_INSPECTION_SECONDS = 30.0
_MAX_FEATURE_TERMS = 4_096
_MAX_SNAPSHOT_BYTES = 250_000 * 1_024
_MAX_GIT_OUTPUT_BYTES = 4_000_000
_LICENSE_NAMES = {"LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING", "COPYING.md"}
_SCANDIR_SUPPORTS_FD = os.scandir in os.supports_fd


class _DirectoryHandle:
    """Descriptor for scandir, with its display path for path-aware wrappers."""

    def __init__(self, descriptor: int, path: Path) -> None:
        self.descriptor = descriptor
        self.path = path

    def __index__(self) -> int:
        return self.descriptor

    def __fspath__(self) -> str:
        return os.fspath(self.path)


@contextmanager
def _scandir_nofollow(path: Path):
    if not _SCANDIR_SUPPORTS_FD:
        _checked_lstat(path)
        with os.scandir(path) as entries:
            yield entries
        return
    descriptor = _open_nofollow(path, directory=True)
    try:
        with os.scandir(_DirectoryHandle(descriptor, path)) as entries:
            yield entries
    finally:
        os.close(descriptor)


def _checked_lstat(path: Path) -> os.stat_result:
    """Portable observed no-link check, including Windows junction/reparse points."""
    path = Path(os.path.abspath(path))
    for component in (*reversed(path.parents), path):
        observed = os.lstat(component)
        if stat.S_ISLNK(observed.st_mode) or getattr(observed, "st_file_attributes", 0) & getattr(
            stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400,
        ):
            raise OSError("symlink or reparse point in inspection path")
    return observed


def _open_nofollow(path: Path, *, directory: bool = False) -> int:
    """POSIX descriptor no-follow; portable observed reparse/signature fallback."""
    path = Path(os.path.abspath(path))
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    directory_flags = flags | getattr(os, "O_DIRECTORY", 0)
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        before = _checked_lstat(path)
        descriptor = os.open(path, directory_flags if directory else flags)
        if _stat_signature(before) != _stat_signature(os.fstat(descriptor)):
            os.close(descriptor)
            raise OSError("inspection path changed during open")
        return descriptor
    descriptor = os.open(path.anchor, directory_flags)
    try:
        for index, component in enumerate(path.parts[1:]):
            final = index == len(path.parts) - 2
            child = os.open(
                component, directory_flags if directory or not final else flags,
                dir_fd=descriptor,
            )
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _stat_signature(value: os.stat_result) -> tuple[int, ...]:
    # On Windows ctime is creation time, not change time (and network filesystem
    # lstat/fstat can report it differently). It cannot detect intervening edits.
    change_time = value.st_ctime_ns if os.name != "nt" else 0
    # Windows lstat infers execute bits from extensions; fstat does not.
    mode = value.st_mode if os.name != "nt" else value.st_mode & ~0o111
    return (value.st_dev, value.st_ino, mode, value.st_size, value.st_mtime_ns, change_time)


class _InspectionSnapshot:
    """Bind bounded static inputs, not HEAD, index state, or an entire repository.

    All included regular-file paths and raw bytes are committed to the digest;
    skipped directories, symlinks and special files are outside this scope.
    Parsers consume the SAME bytes that were hashed, never a subsequent read.
    Metadata rechecks reject observed concurrent edits; this is not an atomic
    filesystem snapshot or a promise that the checkout remains unchanged.
    POSIX uses descriptor-relative no-follow opens. Windows uses observed
    file/directory signatures and ancestor reparse checks, not a race-free
    kernel-enforced no-follow guarantee. Both hash the bytes actually read.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.deadline = time.perf_counter() + _MAX_INSPECTION_SECONDS
        self.bytes_read = 0
        self.valid = True
        self.signatures: dict[Path, tuple[int, ...]] = {}
        self.records: dict[str, tuple[str, int, str]] = {}
        self.git_blobs: dict[str, tuple[str, str, str]] = {}

    def directory(self, path: Path) -> None:
        if not _SCANDIR_SUPPORTS_FD:
            self.signatures[path] = _stat_signature(_checked_lstat(path))
            return
        descriptor = _open_nofollow(path, directory=True)
        try:
            self.signatures[path] = _stat_signature(os.fstat(descriptor))
        finally:
            os.close(descriptor)

    def read(self, path: Path) -> str:
        descriptor: int | None = None
        try:
            if time.perf_counter() >= self.deadline:
                raise OSError("snapshot deadline")
            descriptor = _open_nofollow(path)
            before = os.fstat(descriptor)
            if (not stat.S_ISREG(before.st_mode)
                    or self.bytes_read + before.st_size > _MAX_SNAPSHOT_BYTES):
                raise OSError("snapshot file/byte limit or non-regular input")
            content_hash = hashlib.sha256()
            header = f"blob {before.st_size}\0".encode("ascii")
            blob_sha1 = hashlib.sha1(header, usedforsecurity=False)
            blob_sha256 = hashlib.sha256(header)
            size = 0
            text_chunks = []
            with os.fdopen(descriptor, "rb") as handle:
                descriptor = None
                while True:
                    if time.perf_counter() >= self.deadline:
                        raise OSError("snapshot deadline")
                    data = handle.read(min(65_536, _MAX_SNAPSHOT_BYTES - self.bytes_read + 1))
                    if not data:
                        break
                    size += len(data)
                    self.bytes_read += len(data)
                    if self.bytes_read > _MAX_SNAPSHOT_BYTES or size > before.st_size:
                        raise OSError("snapshot byte limit or growing input")
                    content_hash.update(data)
                    blob_sha1.update(data)
                    blob_sha256.update(data)
                    if before.st_size <= _MAX_READ_BYTES:
                        text_chunks.append(data)
                after = os.fstat(handle.fileno())
            if size != before.st_size or _stat_signature(before) != _stat_signature(after):
                raise OSError("snapshot input changed while reading")
            self.signatures[path] = _stat_signature(after)
            relative = path.relative_to(self.root).as_posix()
            mode = "100755" if before.st_mode & 0o111 else "100644"
            self.records[relative] = (mode, size, content_hash.hexdigest())
            self.git_blobs[relative] = (
                mode, blob_sha1.hexdigest(), blob_sha256.hexdigest(),
            )
            return b"".join(text_chunks).decode("utf-8", errors="replace")
        except OSError:
            self.valid = False
            return ""
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def finish(self, *, complete: bool) -> str | None:
        if not self.valid or not complete:
            return None
        for path, signature in self.signatures.items():
            if time.perf_counter() >= self.deadline:
                return None
            try:
                if stat.S_ISDIR(signature[2]) and not _SCANDIR_SUPPORTS_FD:
                    if _stat_signature(_checked_lstat(path)) != signature:
                        return None
                    continue
                descriptor = _open_nofollow(path, directory=stat.S_ISDIR(signature[2]))
                try:
                    if _stat_signature(os.fstat(descriptor)) != signature:
                        return None
                finally:
                    os.close(descriptor)
            except OSError:
                return None
        payload = ["brief2ship-inspection-inputs-v1", sorted(self.records.items())]
        return hashlib.sha256(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _git_read(root: Path, arguments: list[str]) -> bytes | None:
    """Bound stdout AND elapsed time; only call with read-only metadata commands.

    In particular, never run status/diff/hash-object with filters: even a status
    probe can invoke an arbitrary repository-configured clean filter.
    """
    environment = _clone_environment(os.devnull)
    environment.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
                        "GIT_NO_LAZY_FETCH": "1", "GIT_CONFIG_SYSTEM": os.devnull,
                        "GIT_CONFIG_GLOBAL": os.devnull})
    # Windows process lookup searches cwd before PATH for an unqualified name.
    # Resolve an absolute host Git path, excluding the inspected tree and all
    # relative/empty PATH entries, before setting the subprocess cwd.
    executable = None
    try:
        resolved_root = root.resolve()
    except OSError:
        return None
    for entry in environment["PATH"].split(os.pathsep):
        directory = Path(entry)
        if not entry or not directory.is_absolute():
            continue
        try:
            if directory.resolve().is_relative_to(resolved_root):
                continue
        except OSError:
            continue
        executable = shutil.which(str(directory / ("git.exe" if os.name == "nt" else "git")))
        if executable:
            try:
                resolved_executable = Path(executable).resolve(strict=True)
                if resolved_executable.is_relative_to(resolved_root):
                    executable = None
                    continue
                executable = str(resolved_executable)
            except OSError:
                executable = None
                continue
            break
    if executable is None:
        return None
    command = [
        executable, "--no-pager", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
        "-c", "core.untrackedCache=false", "-c", f"core.excludesFile={os.devnull}",
        "-c", "protocol.allow=never",
        "--git-dir", str(root / ".git"), "--work-tree", str(root), *arguments,
    ]
    try:
        process = subprocess.Popen(command, cwd=root, env=environment, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    output: list[bytes] = []

    def read_output() -> None:
        try:
            assert process.stdout is not None
            output.append(process.stdout.read(_MAX_GIT_OUTPUT_BYTES + 1))
        except OSError:
            pass

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    reader.join(3)
    if reader.is_alive() or not output or len(output[0]) > _MAX_GIT_OUTPUT_BYTES:
        process.kill()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    reader.join(1)
    if process.stdout is not None:
        process.stdout.close()
    if reader.is_alive() or process.returncode != 0 or not output or len(output[0]) > _MAX_GIT_OUTPUT_BYTES:
        return None
    return output[0]


def _git_metadata_safe(root: Path) -> bool:
    """Do not hand Git symlinked metadata, external includes or object stores."""
    git_root = root / ".git"
    queue = deque([(git_root, 0)])
    count = 0
    deadline = time.perf_counter() + 3
    try:
        while queue:
            directory, depth = queue.popleft()
            with _scandir_nofollow(directory) as entries:
                for index, entry in enumerate(entries):
                    count += 1
                    if (count > _MAX_FILES or index >= _MAX_ENTRIES_PER_DIRECTORY
                            or time.perf_counter() >= deadline):
                        return False
                    path = directory / entry.name
                    if entry.is_symlink() or (os.name == "nt" and getattr(
                        entry.stat(follow_symlinks=False), "st_file_attributes", 0,
                    ) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                        return False
                    if entry.is_dir(follow_symlinks=False):
                        if depth >= _MAX_INSPECTION_DEPTH:
                            return False
                        queue.append((path, depth + 1))
                    elif not entry.is_file(follow_symlinks=False):
                        return False
                    elif path.relative_to(git_root).as_posix() in {
                        "commondir", "objects/info/alternates", "objects/info/http-alternates",
                    }:
                        return False
                    elif directory == git_root and entry.name in {"config", "config.worktree"}:
                        text = _safe_text(path)
                        if (not text and entry.stat(follow_symlinks=False).st_size) or re.search(
                            r"(?im)^\s*\[\s*include(?:if)?(?:\s|\])", text,
                        ):
                            return False
    except OSError:
        return False
    return True


def _git_evidence(root: Path, snapshot: _InspectionSnapshot) -> tuple[str | None, bool | None]:
    """HEAD is base evidence. Dirty compares raw bytes, without executing filters.

    A clean verdict requires complete HEAD/index/worktree coverage. Unsupported
    gitfiles (linked worktrees), symlinked metadata, submodules, omitted tracked
    files and failures yield unknown, never a clean fallback.
    """
    try:
        if not stat.S_ISDIR(os.lstat(root / ".git").st_mode):
            return None, None
        _checked_lstat(root / ".git")
    except OSError:
        return None, None
    if not _git_metadata_safe(root):
        return None, None
    head = _git_read(root, ["rev-parse", "--verify", "HEAD"])
    if head is None or not re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})\n?", head):
        return None, None
    commit = head.decode("ascii").strip()
    tree = _git_read(root, ["ls-tree", "-r", "-z", "--full-tree", commit])
    index = _git_read(root, ["ls-files", "--stage", "-z"])
    untracked = _git_read(root, ["ls-files", "--others", "--exclude-standard", "-z"])
    if tree is None or index is None or untracked is None:
        return commit, None
    # Concurrent staging or HEAD movement must not produce a clean verdict.
    if head != _git_read(root, ["rev-parse", "--verify", "HEAD"]) or index != _git_read(
        root, ["ls-files", "--stage", "-z"],
    ):
        return None, None
    try:
        tree_entries = {}
        index_entries = {}
        for record in tree.split(b"\0"):
            if not record:
                continue
            metadata, raw_path = record.split(b"\t", 1)
            mode, kind, oid = metadata.decode("ascii").split()
            if kind != "blob" or mode not in {"100644", "100755"}:
                return commit, None
            tree_entries[os.fsdecode(raw_path)] = (mode, oid)
        for record in index.split(b"\0"):
            if not record:
                continue
            metadata, raw_path = record.split(b"\t", 1)
            mode, oid, stage = metadata.decode("ascii").split()
            if stage != "0":
                return commit, True
            index_entries[os.fsdecode(raw_path)] = (mode, oid)
    except (ValueError, UnicodeError):
        return commit, None
    if index_entries != tree_entries or untracked:
        return commit, True
    unknown = False
    for path, expected in index_entries.items():
        observed = snapshot.git_blobs.get(path)
        if observed is None:
            if any(part in _SKIP_DIRS for part in Path(path).parts[:-1]):
                unknown = True
            else:
                # With complete traversal, an absent formerly regular file (or
                # its replacement by a symlink/special file) is a raw change.
                return commit, True
        elif observed[1 if len(commit) == 40 else 2] != expected[1] or (
            os.name != "nt" and observed[0] != expected[0]
        ):
            return commit, True
    return commit, None if unknown else False


def _gnu_timeout_binary() -> str | None:
    """Return GNU timeout on POSIX; reject incompatible namesakes such as Windows timeout.exe."""
    if os.name != "posix":
        return None
    candidate = shutil.which("timeout")
    if not candidate:
        return None
    try:
        probe = subprocess.run(
            [candidate, "--version"],
            text=True,
            capture_output=True,
            timeout=2,
            check=False,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    version_text = f"{probe.stdout}\n{probe.stderr}"
    return candidate if probe.returncode == 0 and "GNU coreutils" in version_text else None


def _clone_environment(home: str) -> dict[str, str]:
    """Build a secret-minimal Git environment while preserving required OS runtime roots."""
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "HOME": home,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "true",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_LFS_SKIP_SMUDGE": "1",
    }
    if os.name == "nt":
        for key in ("SYSTEMROOT", "WINDIR"):
            if value := os.environ.get(key):
                environment[key] = value
    return environment


def _github_identity(url: str | None) -> tuple[str, str] | None:
    canonical = canonical_repository_url(url)
    if not canonical:
        return None
    parts = urlsplit(canonical)
    if parts.hostname != "github.com":
        return None
    segments = [segment for segment in parts.path.split("/") if segment]
    return (segments[0], segments[1]) if len(segments) == 2 else None


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-.")
    return cleaned[:100] or "candidate"


def _safe_text(path: Path) -> str:
    descriptor: int | None = None
    try:
        descriptor = _open_nofollow(path)
        observed = os.fstat(descriptor)
        if (
            not stat.S_ISREG(observed.st_mode)
            or observed.st_size > _MAX_READ_BYTES
        ):
            return ""
        with os.fdopen(descriptor, "rb", closefd=True) as handle:
            descriptor = None
            data = handle.read(_MAX_READ_BYTES + 1)
            after = os.fstat(handle.fileno())
        if len(data) > _MAX_READ_BYTES or _stat_signature(observed) != _stat_signature(after):
            return ""
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _bounded_tree_size(root: Path) -> int:
    total = 0
    files = 0
    directories = 0
    deadline = time.monotonic() + _MAX_INSPECTION_SECONDS
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    while queue:
        if time.monotonic() >= deadline or directories >= _MAX_INSPECTION_DIRECTORIES:
            return _MAX_REPOSITORY_KB * 1_024 + 1
        directory, depth = queue.popleft()
        directories += 1
        entries = 0
        try:
            with _scandir_nofollow(directory) as scanner:
                for entry in scanner:
                    entries += 1
                    if entries > _MAX_ENTRIES_PER_DIRECTORY:
                        return _MAX_REPOSITORY_KB * 1_024 + 1
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if depth >= _MAX_INSPECTION_DEPTH:
                                return _MAX_REPOSITORY_KB * 1_024 + 1
                            queue.append((directory / entry.name, depth + 1))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        files += 1
                        if files > _MAX_DISK_FILES:
                            return _MAX_REPOSITORY_KB * 1_024 + 1
                        total += entry.stat(follow_symlinks=False).st_size
                        if total > _MAX_REPOSITORY_KB * 1_024:
                            return total
                    except OSError:
                        return _MAX_REPOSITORY_KB * 1_024 + 1
        except OSError:
            return _MAX_REPOSITORY_KB * 1_024 + 1
    return total


def _detect_license(root: Path, reader: Callable[[Path], str] = _safe_text) -> str | None:
    return read_license_evidence(root, reader)


def _valid_poetry_dependency(value: object) -> bool:
    """Recognize supported static declarations; unfamiliar shapes stay unknown."""
    if isinstance(value, str):
        return True
    declarations = value if isinstance(value, list) else [value]
    if not declarations:
        return False
    for declaration in declarations:
        if not isinstance(declaration, dict) or not declaration:
            return False
        for key, member in declaration.items():
            if key in {"optional", "allow-prereleases", "develop"}:
                if not isinstance(member, bool):
                    return False
            elif key == "extras":
                if not isinstance(member, list) or any(not isinstance(extra, str) for extra in member):
                    return False
            elif key in {"version", "python", "platform", "markers", "source", "git", "branch", "tag", "rev", "path", "url"}:
                if not isinstance(member, str):
                    return False
            else:
                return False
    return True


def _requirements_dependency_count(text: str) -> int | None:
    """Count only a static subset; includes, options and markers stay unknown."""
    name = r"[A-Za-z0-9][A-Za-z0-9._-]*"
    extras = rf"(?:\[{name}(?:\s*,\s*{name})*\])?"
    version = r"(?:===|==|!=|~=|<=|>=|<|>)\s*[A-Za-z0-9.*+!_-]+"
    declaration = rf"{name}{extras}(?:\s*{version}(?:\s*,\s*{version})*)?"
    count = 0
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if not re.fullmatch(declaration, line):
            return None
        count += 1
    return count


def _go_dependency_count(text: str) -> int | None:
    """Recognize simple module/require syntax without executing Go tooling."""
    module_path = r"[A-Za-z0-9._~+/-]+"
    version = r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
    count = 0
    in_require = False
    has_module = False
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if in_require:
            if line == ")":
                in_require = False
                continue
            dependency = line
        elif line == "require (":
            in_require = True
            continue
        elif re.fullmatch(rf"module\s+{module_path}", line) and not has_module:
            has_module = True
            continue
        elif re.fullmatch(r"go\s+[0-9]+\.[0-9]+(?:\.[0-9]+)?", line):
            continue
        elif line.startswith("require ") or line.startswith("require\t"):
            dependency = line.split(maxsplit=1)[1]
        else:
            return None
        if not re.fullmatch(rf"{module_path}\s+{version}", dependency):
            return None
        count += 1
    return count if has_module and not in_require else None


def _dependencies_from_manifest(
    path: Path, reader: Callable[[Path], str] = _safe_text, *, root_result: InspectionResult | None = None,
) -> int | None:
    text = reader(path)
    if not text:
        return None
    name = path.name.lower()
    try:
        if name == "package.json":
            data = json.loads(text)
            if not isinstance(data, dict):
                return None
            count = 0
            for key in ("dependencies", "peerDependencies", "optionalDependencies"):
                dependencies = data.get(key, {})
                if not isinstance(dependencies, dict) or any(
                    not isinstance(value, str) for value in dependencies.values()
                ):
                    return None
                count += len(dependencies)
            return count
        if name in {"pyproject.toml", "cargo.toml"}:
            data = tomllib.loads(text)
            if name == "pyproject.toml":
                project = data.get("project", {})
                tool = data.get("tool", {})
                if not isinstance(project, dict) or not isinstance(tool, dict):
                    return None
                poetry = tool.get("poetry", {})
                if not isinstance(poetry, dict):
                    return None
                dependencies = project.get("dependencies", [])
                dynamic = project.get("dynamic", [])
                poetry_dependencies = poetry.get("dependencies", {})
                if (
                    not isinstance(dependencies, list)
                    or any(not isinstance(value, str) for value in dependencies)
                    or not isinstance(dynamic, list)
                    or any(not isinstance(value, str) for value in dynamic)
                    or "dependencies" in dynamic
                    or not isinstance(poetry_dependencies, dict)
                    or any(not _valid_poetry_dependency(value) for value in poetry_dependencies.values())
                ):
                    return None
                # Only the inspected root can declare the artifact's runtime.
                # Recognize simple numeric bounds, not arbitrary version syntax.
                requires = project.get("requires-python")
                if (root_result is not None and isinstance(project.get("name"), str)
                        and project["name"].strip() and "requires-python" not in dynamic
                        and isinstance(requires, str) and re.fullmatch(
                            r"(?:>=|<=|==|>|<)\s*[0-9]+(?:\.[0-9]+){0,2}", requires.strip(),
                        )):
                    root_result.root_requires_python = requires.strip()
                return len(dependencies) + sum(
                    1 for key in poetry_dependencies if key.lower() != "python"
                )
            dependencies = data.get("dependencies", {})
            if not isinstance(dependencies, dict) or any(
                not isinstance(value, (str, dict)) for value in dependencies.values()
            ):
                return None
            return len(dependencies)
        if name.startswith("requirements") and name.endswith(".txt"):
            return _requirements_dependency_count(text)
        if name == "go.mod":
            return _go_dependency_count(text)
    except (json.JSONDecodeError, tomllib.TOMLDecodeError, TypeError, ValueError, RecursionError):
        return None
    return None


def _detect_test_command(
    root: Path, manifests: list[str], test_files: list[str],
    reader: Callable[[Path], str] = _safe_text,
) -> list[str]:
    names = {Path(value).name.lower() for value in manifests}
    if "package.json" in names and Path("/usr/bin/npm").is_file():
        try:
            package = json.loads(reader(root / "package.json"))
        except (json.JSONDecodeError, RecursionError):
            package = {}
        scripts = package.get("scripts", {}) if isinstance(package, dict) else {}
        script = scripts.get("test") if isinstance(scripts, dict) else None
        if isinstance(script, str) and script.strip() and "no test specified" not in script.lower():
            return ["/usr/bin/npm", "test", "--offline", "--ignore-scripts"]
    if "cargo.toml" in names and Path("/usr/bin/cargo").is_file():
        return ["/usr/bin/cargo", "test", "--offline"]
    if "go.mod" in names and Path("/usr/bin/go").is_file():
        return ["/usr/bin/go", "test", "./..."]
    if test_files and any(path.endswith(".py") for path in test_files):
        python = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
        return [python, "-m", "unittest", "discover", "-s", "tests", "-v"]
    return []


def inspect_tree(root: Path, repository_url: str) -> InspectionResult:
    root = Path(os.path.abspath(root))
    result = InspectionResult(repository_url=repository_url, clone_path=str(root), status="inspected")
    snapshot = _InspectionSnapshot(root)
    retained_text: dict[Path, str] = {}
    traversal_complete = True
    dependency_counts: list[int] = []
    dependency_evidence_incomplete = False
    file_count = 0
    language_suffixes: set[str] = set()
    feature_terms: dict[str, None] = {}
    deadline = time.monotonic() + _MAX_INSPECTION_SECONDS
    directories = 0
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    stop = False
    warned: set[str] = set()

    def partial(key: str, message: str, *, traversal_incomplete: bool = True) -> None:
        nonlocal dependency_evidence_incomplete, traversal_complete
        result.status = "partial"
        if traversal_incomplete:
            dependency_evidence_incomplete = True
            traversal_complete = False
        if key not in warned:
            warned.add(key)
            result.warnings.append(message)

    while queue and not stop:
        if time.monotonic() >= deadline:
            partial("deadline", "inspection stopped at wall-clock deadline")
            break
        if directories >= _MAX_INSPECTION_DIRECTORIES:
            partial(
                "directories",
                f"inspection stopped at {_MAX_INSPECTION_DIRECTORIES} directories",
            )
            break
        directory, depth = queue.popleft()
        directories += 1
        entries: list[os.DirEntry[str]] = []
        try:
            snapshot.directory(directory)
            with _scandir_nofollow(directory) as scanner:
                for entry in scanner:
                    if len(entries) >= _MAX_ENTRIES_PER_DIRECTORY:
                        partial(
                            "entries",
                            f"inspection directory entry cap {_MAX_ENTRIES_PER_DIRECTORY} reached",
                        )
                        break
                    entries.append(entry)
        except OSError as exc:
            partial("read-error", f"inspection skipped unreadable directory: {exc}")
            continue
        entries.sort(key=lambda entry: (entry.name.lower(), entry.name))
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in _SKIP_DIRS:
                        continue
                    if depth >= _MAX_INSPECTION_DEPTH:
                        partial(
                            "depth",
                            f"inspection depth cap {_MAX_INSPECTION_DEPTH} reached",
                        )
                    else:
                        queue.append((directory / entry.name, depth + 1))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                partial("entry-error", "inspection skipped an unreadable filesystem entry")
                continue

            file_count += 1
            if file_count > _MAX_FILES:
                partial("files", f"inspection stopped at {_MAX_FILES} files")
                stop = True
                break
            path = directory / entry.name
            relative = path.relative_to(root).as_posix()
            lower = relative.lower()
            filename = entry.name
            text = snapshot.read(path)
            if path.parent == root and filename in _LICENSE_NAMES | {"package.json"}:
                retained_text[path] = text
            if path.suffix.lower() in _SOURCE_SUFFIXES:
                result.source_file_count += 1
                language_suffixes.add(path.suffix.lower())
            if filename.lower() in _MANIFEST_NAMES or lower.startswith("requirements") and lower.endswith(".txt"):
                result.manifest_files.append(relative)
                count = _dependencies_from_manifest(
                    path, lambda _: text, root_result=result if relative == "pyproject.toml" else None,
                )
                if count is not None:
                    dependency_counts.append(count)
                else:
                    dependency_evidence_incomplete = True
                    result.warnings.append(f"dependency declarations could not be determined: {relative}")
            if lower.startswith(("tests/", "test/", "spec/", "specs/")) or re.search(r"(^|/)(test_|.*[._]test\.)", lower):
                if len(result.test_files) < 200:
                    result.test_files.append(relative)
            if lower.startswith(".github/workflows/") or lower in {".gitlab-ci.yml", "azure-pipelines.yml", "circle.yml"}:
                result.ci_files.append(relative)
            if lower.startswith(("docs/", "doc/")) or filename.lower().startswith("readme"):
                if len(result.docs_files) < 200:
                    result.docs_files.append(relative)
                if filename.lower().startswith("readme"):
                    for match in re.finditer(r"[a-z0-9][a-z0-9_.-]{1,40}", text.lower()):
                        term = match.group()
                        if term in feature_terms:
                            continue
                        if len(feature_terms) >= _MAX_FEATURE_TERMS:
                            partial(
                                "feature-terms", f"README feature evidence capped at {_MAX_FEATURE_TERMS} terms",
                                traversal_incomplete=False,
                            )
                            break
                        feature_terms[term] = None
            if lower.startswith(("examples/", "example/", "samples/", "demo/")):
                if len(result.example_files) < 200:
                    result.example_files.append(relative)
    result.dependency_count = (
        sum(dependency_counts) if dependency_counts and not dependency_evidence_incomplete else None
    )
    result.license = _detect_license(root, lambda path: retained_text.get(path, ""))
    suffix_map = {".py": "Python", ".js": "JavaScript", ".jsx": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript", ".rs": "Rust", ".go": "Go", ".java": "Java", ".kt": "Kotlin"}
    result.languages = sorted({suffix_map[value] for value in language_suffixes if value in suffix_map})
    result.feature_terms = list(feature_terms)
    result.test_command = _detect_test_command(
        root, result.manifest_files, result.test_files, lambda path: retained_text.get(path, ""),
    )
    result.commit, result.worktree_dirty = _git_evidence(root, snapshot)
    result.snapshot_sha256 = snapshot.finish(complete=traversal_complete)
    if result.snapshot_sha256 is None:
        result.worktree_dirty = None
        partial("snapshot", "inspection snapshot is unknown/unpinned: incomplete, changed, unreadable, "
                "or input byte/time limits exceeded",
                traversal_incomplete=False)
    return result


def run_sandboxed_tests(root: Path, command: list[str], *, timeout_seconds: int = 90) -> TestReceipt:
    if not command:
        return TestReceipt(status="blocked", limitation="no supported offline test command detected")
    bwrap = shutil.which("bwrap")
    prlimit = shutil.which("prlimit")
    timeout_command = shutil.which("timeout")
    if not bwrap or not prlimit or not timeout_command or os.name != "posix":
        return TestReceipt(
            status="blocked",
            command=command,
            sandbox="unavailable",
            limitation="Bubblewrap, prlimit, and timeout are required; unsafe fallback is forbidden",
        )
    current_tasks = 0
    proc = Path("/proc")
    if proc.is_dir():
        for status in proc.glob("[0-9]*/status"):
            try:
                values = status.read_text(encoding="utf-8", errors="replace").splitlines()
                if any(line.startswith("Uid:") and int(line.split()[1]) == os.getuid() for line in values):
                    current_tasks += len(list(status.parent.joinpath("task").iterdir()))
            except (OSError, ValueError, IndexError):
                continue
    process_limit = min(4_096, max(32, current_tasks + 16))
    temporary_workspace = Path(tempfile.mkdtemp(prefix="brief2ship-sandbox-"))
    execution_root = temporary_workspace / "work"
    empty_root = temporary_workspace / "empty"
    try:
        shutil.copytree(
            root,
            execution_root,
            symlinks=True,
            ignore=shutil.ignore_patterns(*_SKIP_DIRS),
        )
        empty_root.mkdir()
    except OSError as exc:
        shutil.rmtree(temporary_workspace, ignore_errors=True)
        return TestReceipt(
            status="blocked",
            command=command,
            sandbox="copy-failed",
            limitation=f"could not create disposable sandbox worktree: {exc}",
        )
    sandbox = [
        prlimit,
        f"--nproc={process_limit}",
        "--as=536870912",
        "--cpu=60",
        "--fsize=104857600",
        "--",
        timeout_command,
        "--signal=KILL",
        str(timeout_seconds),
        bwrap,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--ro-bind-try",
        "/bin",
        "/bin",
        "--ro-bind-try",
        "/lib",
        "/lib",
        "--ro-bind-try",
        "/lib64",
        "/lib64",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--ro-bind",
        str(empty_root.resolve()),
        "/tmp",
        "--ro-bind",
        str(empty_root.resolve()),
        "/home",
        "--ro-bind",
        str(execution_root.resolve()),
        "/work",
        "--remount-ro",
        "/",
        "--chdir",
        "/work",
        "--setenv",
        "HOME",
        "/home",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "PIP_NO_INDEX",
        "1",
        "--setenv",
        "npm_config_offline",
        "true",
        "--setenv",
        "CARGO_NET_OFFLINE",
        "true",
        "--",
        *command,
    ]
    stdout_file = tempfile.NamedTemporaryFile(
        prefix="brief2ship-test-out-", dir=temporary_workspace, delete=False
    )
    stderr_file = tempfile.NamedTemporaryFile(
        prefix="brief2ship-test-err-", dir=temporary_workspace, delete=False
    )
    stdout_path, stderr_path = Path(stdout_file.name), Path(stderr_file.name)
    started = time.monotonic()
    try:
        with stdout_file, stderr_file:
            process = subprocess.run(
                sandbox,
                stdin=subprocess.DEVNULL,
                stdout=stdout_file,
                stderr=stderr_file,
                timeout=timeout_seconds + 10,
                check=False,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            )
        duration = round(time.monotonic() - started, 3)
        stdout = stdout_path.read_text(encoding="utf-8", errors="replace")[-20_000:]
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace")[-20_000:]
        combined = f"{stdout}\n{stderr}".lower()
        if process.returncode == 0 and re.search(r"ran 0 tests|no tests (?:ran|found)|\b0 passed\b", combined):
            status = "zero_tests"
        elif process.returncode == 0:
            status = "passed"
        elif process.returncode in {124, 137} and duration >= timeout_seconds * 0.9:
            status = "timeout"
        elif process.returncode < 0:
            status = "signaled"
        else:
            status = "failed"
        return TestReceipt(
            status=status,
            command=command,
            exit_code=process.returncode,
            duration_seconds=duration,
            stdout_tail=stdout,
            stderr_tail=stderr,
            sandbox="bubblewrap/no-network/cleared-env/disposable-worktree/read-only-filesystem/resource-limited",
        )
    except subprocess.TimeoutExpired as exc:
        return TestReceipt(
            status="timeout",
            command=command,
            duration_seconds=round(time.monotonic() - started, 3),
            stderr_tail=str(exc),
            sandbox="bubblewrap/no-network/cleared-env/disposable-worktree/read-only-filesystem/resource-limited",
        )
    except OSError as exc:
        return TestReceipt(
            status="sandbox_error",
            command=command,
            duration_seconds=round(time.monotonic() - started, 3),
            stderr_tail=str(exc),
            sandbox="bubblewrap/no-network/cleared-env/disposable-worktree/read-only-filesystem/resource-limited",
        )
    finally:
        stdout_path.unlink(missing_ok=True)
        stderr_path.unlink(missing_ok=True)
        shutil.rmtree(temporary_workspace, ignore_errors=True)


class RepositoryInspector:
    def __init__(self, client: DiscoveryHttpClient, root: Path) -> None:
        self.client = client
        self.root = root

    def _hydrate_github(self, candidate: Candidate) -> str | None:
        identity = _github_identity(candidate.repository_url)
        if not identity:
            return "only canonical public GitHub HTTPS repositories can be cloned"
        owner, repo = identity
        endpoint = f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        try:
            data, _ = self.client.get_json(
                endpoint,
                headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
            )
        except DiscoverySourceError as exc:
            return str(exc)
        if not isinstance(data, dict):
            return "GitHub repository metadata was not an object"
        # Validate the full repository payload before publishing any fields to
        # the candidate: discovery reranks it even when inspection fails later.
        for field in ("private", "archived"):
            value = data.get(field)
            if value is not None and not isinstance(value, bool):
                raise ValueError(f"GitHub repository {field} must be a boolean")
        if data.get("private"):
            return "private GitHub repositories are outside the public discovery policy"
        for field in ("size", "stargazers_count", "forks_count", "subscribers_count", "open_issues_count"):
            value = data.get(field)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise ValueError(f"GitHub repository {field} must be a non-negative integer")
        topics = data.get("topics", [])
        license_data = data.get("license")
        if not isinstance(topics, list) or any(not isinstance(value, str) for value in topics):
            raise ValueError("GitHub repository topics must be a list of strings")
        if license_data is not None and not isinstance(license_data, dict):
            raise ValueError("GitHub repository license must be an object or null")
        for field in ("language", "pushed_at", "homepage"):
            value = data.get(field)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"GitHub repository {field} must be a string or null")
        spdx_id = (license_data or {}).get("spdx_id")
        if spdx_id is not None and not isinstance(spdx_id, str):
            raise ValueError("GitHub repository license spdx_id must be a string or null")
        candidate.repository_size_kb = data.get("size")
        candidate.archived = bool(data.get("archived"))
        candidate.updated_at = data.get("pushed_at") or candidate.updated_at
        candidate.stars = int(data.get("stargazers_count") or candidate.stars or 0)
        candidate.forks = int(data.get("forks_count") or candidate.forks or 0)
        candidate.watchers = int(data.get("subscribers_count") or candidate.watchers or 0)
        candidate.open_issues = int(data.get("open_issues_count") or candidate.open_issues or 0)
        candidate.open_issues_exact = False
        candidate.homepage = str(data.get("homepage") or candidate.homepage or "") or None
        candidate.language = data.get("language") or candidate.language
        candidate.topics = sorted(set(candidate.topics + topics))
        candidate.license = candidate.license or str((license_data or {}).get("spdx_id") or "") or None
        contributors_endpoint = f"{endpoint}/contributors?per_page=1&anon=true"
        try:
            contributors, contributors_payload = self.client.get_json(
                contributors_endpoint,
                headers={"Accept": "application/vnd.github+json"},
            )
            if isinstance(contributors, list):
                candidate.contributors = len(contributors)
                link = contributors_payload.headers.get("link") or ""
                last = re.search(r"[?&]page=(\d+)>;\s*rel=\"last\"", link)
                if last:
                    candidate.contributors = int(last.group(1))
        except (DiscoverySourceError, ValueError):
            candidate.contributors = None
        issues_endpoint = "https://api.github.com/search/issues?" + urlencode(
            {
                "q": f"repo:{owner}/{repo} is:issue is:open",
                "per_page": 1,
            }
        )
        try:
            issues, _ = self.client.get_json(
                issues_endpoint,
                headers={"Accept": "application/vnd.github+json"},
            )
            if isinstance(issues, dict) and isinstance(issues.get("total_count"), int):
                candidate.open_issues = int(issues["total_count"])
                candidate.open_issues_exact = True
        except DiscoverySourceError:
            pass
        profile_endpoint = f"{endpoint}/community/profile"
        try:
            profile_payload = self.client.request(
                profile_endpoint,
                headers={"Accept": "application/vnd.github+json"},
                allowed_statuses=(200, 404),
            )
            if profile_payload.status == 200:
                profile = profile_payload.json()
                files = profile.get("files") if isinstance(profile, dict) else {}
                candidate.security_policy = bool((files or {}).get("security"))
            else:
                candidate.security_policy = False
        except DiscoverySourceError:
            candidate.security_policy = None
        return None

    @staticmethod
    def _apply_inspection_evidence(
        candidate: Candidate,
        result: InspectionResult,
    ) -> None:
        package_scope = candidate.source in {"pypi", "npm", "crates", "huggingface"}
        if result.license and not package_scope:
            if candidate.license and candidate.license != result.license:
                candidate.repository_evidence["prior_metadata_license"] = candidate.license
            candidate.license = result.license
            candidate.license_kind = "file"
        if result.dependency_count is not None and not package_scope:
            candidate.dependency_count = result.dependency_count
        if result.test_files:
            candidate.test_signals.append("repository test files")
        if result.ci_files:
            candidate.test_signals.append("repository CI")
        if result.docs_files:
            candidate.reuse_signals.append("repository documentation")
        if result.example_files:
            candidate.reuse_signals.append("repository examples")

    def _inspect_local(
        self,
        candidate: Candidate,
        *,
        run_tests: bool,
    ) -> InspectionResult:
        if not candidate.local_path:
            return InspectionResult(
                repository_url=candidate.url,
                status="blocked",
                warnings=["local candidate has no local_path"],
            )
        supplied = Path(candidate.local_path).expanduser()
        try:
            _checked_lstat(supplied)
            if _SCANDIR_SUPPORTS_FD:
                descriptor = _open_nofollow(supplied, directory=True)
                os.close(descriptor)
            resolved = supplied.resolve(strict=True)
        except OSError as exc:
            return InspectionResult(
                repository_url=candidate.url,
                status="blocked",
                warnings=[f"local candidate could not be resolved: {exc}"],
            )
        if supplied.is_symlink() or not resolved.is_dir():
            return InspectionResult(
                repository_url=candidate.url,
                status="blocked",
                warnings=["local candidate must be a real directory, not a symlink"],
            )
        checkout_bytes = _bounded_tree_size(resolved)
        if checkout_bytes > _MAX_REPOSITORY_KB * 1_024:
            return InspectionResult(
                repository_url=candidate.url,
                status="blocked",
                warnings=["local repository exceeds retained disk/file inspection limits"],
            )
        result = inspect_tree(
            resolved,
            candidate.repository_url or candidate.url,
        )
        result.clone_path = str(resolved)
        self._apply_inspection_evidence(candidate, result)
        if run_tests:
            result.test_receipt = run_sandboxed_tests(resolved, result.test_command)
        return result

    def inspect(self, candidate: Candidate, *, run_tests: bool = False) -> InspectionResult:
        try:
            return self._inspect_candidate(candidate, run_tests=run_tests)
        except (DiscoverySourceError, OSError, ValueError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
            return InspectionResult(
                repository_url=candidate.repository_url or candidate.url,
                status="failed",
                warnings=[f"inspection could not read candidate evidence ({type(exc).__name__}): {exc}"],
            )

    def _inspect_candidate(self, candidate: Candidate, *, run_tests: bool = False) -> InspectionResult:
        if candidate.deprecated or candidate.gated or candidate.disabled:
            return InspectionResult(
                repository_url=candidate.repository_url or "",
                status="blocked",
                warnings=["candidate is deprecated, gated, yanked, or disabled"],
            )
        if candidate.local_path:
            return self._inspect_local(candidate, run_tests=run_tests)
        repository_url = canonical_repository_url(candidate.repository_url)
        if not repository_url:
            return InspectionResult(
                repository_url=candidate.repository_url or "",
                status="blocked",
                warnings=["candidate has no canonical repository URL"],
            )
        candidate.repository_url = repository_url
        warning = self._hydrate_github(candidate)
        if warning:
            return InspectionResult(repository_url=repository_url, status="blocked", warnings=[warning])
        if candidate.archived:
            return InspectionResult(repository_url=repository_url, status="blocked", warnings=["repository is archived"])
        if candidate.repository_size_kb is None or candidate.repository_size_kb > _MAX_REPOSITORY_KB:
            return InspectionResult(
                repository_url=repository_url,
                status="blocked",
                warnings=[f"repository size is unknown or exceeds {_MAX_REPOSITORY_KB} KB"],
            )
        self.root.mkdir(parents=True, exist_ok=True)
        repository_suffix = hashlib.sha256(repository_url.encode("utf-8")).hexdigest()[:12]
        target = self.root / f"{_slug(candidate.name)}-{repository_suffix}"
        if target.exists():
            return InspectionResult(repository_url=repository_url, status="blocked", warnings=[f"clone target already exists: {target}"])
        env = _clone_environment(str(self.root.resolve()))
        command = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "credential.helper=",
            "-c",
            "filter.lfs.smudge=",
            "-c",
            "filter.lfs.required=false",
            "-c",
            "http.followRedirects=false",
            "clone",
            "--depth=1",
            "--filter=blob:limit=1m",
            "--no-tags",
            "--single-branch",
            repository_url,
            str(target),
        ]
        timeout_binary = _gnu_timeout_binary()
        bounded_command = (
            [timeout_binary, "--signal=KILL", "--kill-after=5", "120", *command]
            if timeout_binary
            else command
        )
        try:
            process = subprocess.run(
                bounded_command,
                text=True,
                capture_output=True,
                timeout=130,
                check=False,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return InspectionResult(repository_url=repository_url, status="failed", warnings=[f"clone failed: {exc}"])
        if process.returncode != 0:
            return InspectionResult(
                repository_url=repository_url,
                status="failed",
                warnings=[f"clone failed: {process.stderr[-2_000:].strip()}"],
            )
        checkout_bytes = _bounded_tree_size(target)
        if checkout_bytes > _MAX_REPOSITORY_KB * 1_024:
            shutil.rmtree(target, ignore_errors=True)
            return InspectionResult(
                repository_url=repository_url,
                status="blocked",
                warnings=["cloned repository exceeded retained disk/file limits and was deleted"],
            )
        result = inspect_tree(target, repository_url)
        self._apply_inspection_evidence(candidate, result)

        if run_tests:
            result.test_receipt = run_sandboxed_tests(target, result.test_command)
        return result
