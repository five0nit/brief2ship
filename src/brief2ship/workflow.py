"""Opt-in local project commands. Heavy delivery tools load only when needed."""

from __future__ import annotations

import json
from pathlib import Path

from .brief import MODES, PACKS, intake, read_project
from .render import atomic_write


def register(commands) -> None:
    def command(name, description):
        parser = commands.add_parser(name, help=description, description=description)
        parser.add_argument("--project", type=Path, default=Path("brief2ship.json"))
        parser.set_defaults(handler=run)
        return parser

    start = command(
        "start",
        "Turn a rough idea into an offline project brief and acceptance checks.",
    )
    start.add_argument("idea")
    start.add_argument("--kind", choices=tuple(PACKS))
    start.add_argument("--mode", choices=MODES)
    start.add_argument(
        "--pattern",
        type=Path,
        help="Reuse only kind and design from an existing project",
    )
    for name in ("outcome", "audience", "design"):
        start.add_argument("--" + name)
    for name in ("need", "constraint", "accept", "reference"):
        start.add_argument("--" + name, action="append", default=[])
    command("answer", "Resolve the open question and regenerate checks.").add_argument(
        "response"
    )
    command("status", "Show the current plan, acceptance criteria and next action.")
    choose = command(
        "solve",
        "Compare owned tools, native capabilities, OpenAPI operations and discovery receipts.",
    )
    choose.add_argument(
        "--owned", action="append", default=[], metavar="TOOL=NEED,NEED"
    )
    choose.add_argument(
        "--native",
        action="store_true",
        help="Check known executable names on PATH; never run them",
    )
    for name in ("api", "receipt"):
        choose.add_argument("--" + name, type=Path, action="append", default=[])
    verify = command(
        "verify",
        "Record a full review round. Artifact and evidence relative to project folder.",
    )
    verify.add_argument("--artifact", type=Path, required=True)
    verify.add_argument(
        "--pass", dest="passed", action="append", default=[], metavar="ID=FILE"
    )
    verify.add_argument(
        "--fail", dest="failed", action="append", default=[], metavar="ID=REASON"
    )
    verify.add_argument(
        "--review", help="Observations from inspecting screenshots or rendered pages"
    )
    verify.add_argument(
        "--reassess", help="Revised approach after exhausting the retry budget"
    )
    ship = command(
        "ship", "Recheck artifact and evidence; create a new local handoff ZIP."
    )
    ship.add_argument("--output", type=Path, required=True)
    ship.add_argument("--instructions", required=True)


def show(p: dict, path: Path) -> None:
    print(f"{p['kind']} / {p['mode']} | {p['outcome']}\n{path}")
    if p.get("question"):
        print(p["question"])
        print("Use brief2ship answer to record your response.")
    print("Direction:", p["design"])
    plan = p["discovery_plan"]
    print(
        "Suggested search:",
        ", ".join(plan["sources"]),
        "| inspect",
        plan["inspect_top"],
    )
    solution = p["solution"]
    if solution:
        print(solution["route"], "|", solution["next_step"])
        for tool in solution["components"]:
            print(tool["name"], "→", ", ".join(tool["covers"]))
        for need in solution["missing"]:
            print("Gap:", need)
        for reason in solution["skipped"]:
            print("Skipped:", reason)
    v = p["verification"]
    for key, criterion in p["checks"].items():
        state = v.get("failed", {}).get(key) or (
            "reported pass" if key in v.get("passed", {}) else "open"
        )
        print(f"{key} [{state}] {criterion}")
    if p["question"]:
        return
    if p["attempts"] >= 3:
        print("Stop and reassess before another review.")
    elif v and not v.get("failed"):
        from .delivery import current

        print(
            "Ready to package." if current(p, path) else "Stale evidence: verify again."
        )
    elif p["attempts"]:
        print("Fix failed checks, then repeat the full review.")


def run(args) -> int:
    path = args.project
    cmd = args.command
    if cmd == "start":
        p = intake(args)
        with path.open("x", encoding="utf8") as stream:
            json.dump(p, stream, indent=2)
            stream.write("\n")
        show(p, path)
        return 0
    p = read_project(path)
    code = 0
    if cmd in ("solve", "verify", "ship") and p["question"]:
        show(p, path)
        return 5
    if cmd == "ship":
        from .delivery import ship

        return ship(p, args)
    if cmd == "answer":
        from .brief import answer

        answer(p, args.response)
    if cmd == "solve":
        from .solutions import solve

        solution = solve(p, args)
        if solution != p["solution"]:
            p.update(solution=solution, verification={})
    if cmd == "verify":
        from .delivery import verify

        code = 0 if verify(p, args) else 5
    if cmd != "status":
        content = json.dumps(p, indent=2) + "\n"
        if len(content) > 10_000_000:
            raise ValueError("project exceeds 10 MB; reduce inputs")
        atomic_write(path, content)
    show(p, path)
    return code
