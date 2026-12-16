"""Bind human/agent attestations to exact files; never run their contents."""

from __future__ import annotations

import json
import re
import struct
import zlib
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from .brief import clean

VISUAL = {"mobile", "desktop", "pages"}


def check_image(data: bytes, key: str) -> None:
    """Bounded checks for non-interlaced 8-bit browser PNGs, not visual judgment."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError(f"{key}: expected a PNG screenshot")
    pos = 8
    body = bytearray()
    width = height = channels = 0
    for _ in range(4096):
        if pos + 12 > len(data):
            raise ValueError("missing PNG end")
        count, tag = struct.unpack_from(">I4s", data, pos)
        end = pos + 8 + count
        if end + 4 > len(data) or zlib.crc32(data[pos + 4 : end]) != int.from_bytes(
            data[end : end + 4], "big"
        ):
            raise ValueError("damaged PNG")
        chunk = data[pos + 8 : end]
        pos = end + 4
        if not width:
            if tag != b"IHDR" or count != 13:
                raise ValueError("invalid PNG header")
            width, height, depth, color, comp, mode, interlace = struct.unpack(
                ">IIBBBBB", chunk
            )
            channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color, 0)
            if (
                not channels
                or depth != 8
                or comp
                or mode
                or interlace
                or min(width, height) < 200
                or width * height > 16_000_000
                or (key == "mobile" and width > 768)
                or (key == "desktop" and width < 1024)
            ):
                raise ValueError(
                    f"{key}: use 8-bit non-interlaced PNG, phone <=768px, desktop >=1024px, up to 16 MP"
                )
        elif tag == b"IDAT":
            body.extend(chunk)
        elif tag == b"IEND" and not count and pos == len(data):
            break
        elif tag[0] < 97 and tag != b"PLTE":
            raise ValueError("unexpected PNG chunk")
    else:
        raise ValueError("too many PNG chunks")
    row = width * channels + 1
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(body, row * height + 1)
    except zlib.error as exc:
        raise ValueError("invalid PNG compression") from exc
    if (
        not decoder.eof
        or decoder.unused_data
        or len(raw) != row * height
        or max(raw[::row]) > 4
    ):
        raise ValueError("invalid PNG data")


def snapshot(project: Path, path: Path, key: str = "") -> tuple[dict, bytes]:
    root = project.parent.resolve()
    source = root / path
    real = source.resolve()
    if (
        not real.is_relative_to(root)
        or source.is_symlink()
        or not real.is_file()
        or real.samefile(project)
    ):
        raise ValueError(
            "use regular files within the project directory, not the project record"
        )
    limit = 16_000_000 if key else 100_000_000
    with real.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError(f"expected 1..{limit} bytes: {path}")
    if key in VISUAL:
        check_image(data, key)
    return {
        "path": real.relative_to(root).as_posix(),
        "sha256": sha256(data).hexdigest(),
    }, data


def contract(p: dict) -> str:
    fields = {
        k: v
        for k, v in p.items()
        if k not in ("verification", "history", "attempts", "delivery")
    }
    return sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def verify(p: dict, args) -> bool:
    if p["question"]:
        return False
    if p["attempts"] >= 3:
        if not args.reassess:
            raise ValueError("retry limit: supply --reassess with a revised approach")
        p["history"].append({"reassess": clean(args.reassess)})
        p["attempts"] = 0
    artifact = snapshot(args.project, args.artifact)[0]
    passed: dict[str, dict] = {}
    failed: dict[str, str] = {}
    for entry in args.passed + args.failed:
        key, sep, value = entry.partition("=")
        if not sep or key not in p["checks"] or key in passed or key in failed:
            raise ValueError(f"unknown or duplicate check: {key}")
        if entry in args.failed:
            failed[key] = clean(value)
        else:
            proof = snapshot(args.project, Path(value), key)[0]
            if proof["sha256"] == artifact["sha256"]:
                raise ValueError("provide independent test evidence, not the artifact")
            passed[key] = proof
    review = clean(args.review) if args.review else None
    if VISUAL.intersection(passed) and not review:
        raise ValueError("visual checks require --review notes")
    for key in p["checks"]:
        if key not in passed:
            failed.setdefault(key, "missing evidence")
    p["attempts"] = p["attempts"] + 1 if failed else 0
    p["history"].append({"artifact": artifact["sha256"], "failed": failed})
    p["history"] = p["history"][-20:]
    p["verification"] = dict(
        artifact=artifact,
        passed=passed,
        failed=failed,
        review=review,
        contract=contract(p),
    )
    return not failed


def current(p: dict, project: Path) -> tuple[str, bytes] | None:
    if p["question"]:
        return None
    v = p["verification"]
    try:
        if (
            v["failed"]
            or set(v["passed"]) != set(p["checks"])
            or v["contract"] != contract(p)
            or (VISUAL.intersection(p["checks"]) and not clean(v["review"]))
        ):
            return None
        artifact, data = snapshot(project, Path(v["artifact"]["path"]))
        if artifact != v["artifact"]:
            return None
        for key, record in v["passed"].items():
            if (
                record != snapshot(project, Path(record["path"]), key)[0]
                or record["sha256"] == artifact["sha256"]
            ):
                return None
        return Path(artifact["path"]).name, data
    except (AttributeError, KeyError, ValueError, TypeError, OSError, RuntimeError):
        return None


def ship(p: dict, args) -> int:
    if p["question"]:
        print("Not ready: use brief2ship answer before verification and delivery.")
        return 5
    result = current(p, args.project)
    if not result:
        print("Not ready: missing, failed or stale evidence. Run verify again.")
        return 5
    name, data = result
    instructions = clean(args.instructions)
    if re.search(r"[\\:\x00-\x1f]", name) or name.rstrip(" .") != name:
        raise ValueError("use a portable artifact filename")
    digest = sha256(data).hexdigest()
    intro = f"# Getting started\n\nOpen `files/{name}`.\n\n{instructions}\n\nSee QA.md for review coverage and integrity.\n"
    qa = f"# Review record\n\nArtifact SHA-256: `{digest}`\n\nReported passes (not independent certification):\n\n"
    qa += "".join(
        f"- {key}: `{record['sha256']}`\n"
        for key, record in p["verification"]["passed"].items()
    )
    with args.output.open("xb") as stream:
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("START-HERE.md", intro)
            archive.writestr("QA.md", qa)
            archive.writestr("files/" + name, data)
    print(f"Packaged {args.output} | artifact SHA-256 {digest}")
    return 0
