# From one sentence to a checked handoff

## Start in a fresh directory

```sh
brief2ship start "Automate invoice exports" --need "list invoices" --need "export csv"
brief2ship status
brief2ship solve --owned "ERP=list invoices,export csv"
```

If the ERP already does both jobs, test that route before commissioning software. A `no-build` recommendation is not proof of access or coverage. Repeat `--owned` for other tools. Add `--native` to check known utility names on PATH without running them, `--api spec.json` for local OpenAPI 3 operations, or `--receipt run/discovery.json` for a discovery decision. Use matching capability labels: this is normalized text matching, not semantic search. The planner proposes combinations; investigate gaps, compatibility, rights and cost yourself. It does not call APIs or install anything.

`start` creates `brief2ship.json`; choose `--project PATH` on each command for a different file. Treat it and caches as private working data, not release files. `answer "..."` resolves an open question. Changes to the brief or solution require fresh verification. Supply `--audience`, `--outcome`, `--design`, repeated `--constraint`, `--reference` and `--accept` when known. A reference is a label, not a download. With consent, `--pattern` can carry over kind and design from another project, not its evidence.

## Do only relevant work

Choose `--mode quick`, `standard` or `comprehensive`, or let the brief route the work. Risk can raise the minimum. Modes guide the agent; they do not launch discovery. Use narrow public queries only when appropriate. For example:

```sh
brief2ship discover "CSV export" --sources github,pypi --per-source 2 --inspect-top 2 --workers 2 --total-timeout 25 --reuse-cache .search-cache --output run --summary
```

Use a fresh output directory per run. `--workers 1` requests serial searches; default 3, maximum 4. Optional search cache reuses eligible public observations for 24 hours, not decisions. Use `--refresh-cache` for a fresh lookup. Local projects, authenticated searches and resume have separate handling. Do not use a shared or untrusted cache. Check source failures and incomplete results before relying on a decision. `python scripts/benchmark-workflow.py` measures CLI startup and controlled provider delays, not Internet performance.

## Verify and deliver

In a separate fresh folder, run `brief2ship start "Simple script to sort names"`. Build and exercise the script first. With a real `sort.py` and test transcript `test.log` in that folder:

```sh
brief2ship verify --artifact sort.py --pass outcome=test.log --pass sample=test.log
brief2ship ship --instructions "Run python files/sort.py with names on standard input." --output delivery.zip
```

Use the actual check IDs shown for your project. Submit the full evidence set each round. For failures use `--fail ID=reason`; after two retries, revisit the plan before using `--reassess "reason"`. Keep artifacts and evidence inside the project. For a multi-file deliverable first prepare and test a self-contained archive. Visual checks require rendered PNG files and `--review` notes. Use non-interlaced 8-bit captures, phone width at most 768 pixels and desktop width at least 1024. Review content and behavior directly: hashes and image checks cannot decide whether the result looks right or whether test claims are true.

Incomplete checks or changed files block delivery. The local ZIP includes the artifact, `START-HERE.md` and `QA.md`. Check their contents for private details before sharing. No automatic deployment or publication.
