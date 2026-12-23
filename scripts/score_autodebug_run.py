#!/usr/bin/env python3
"""Score one Auto Debug run against a planted-bug ground-truth file.

This script only reads artifacts produced by ``lie auto-debug``. It never
modifies the run, its repository copy, or the source fixture.

Usage:
    python scripts/score_autodebug_run.py <run-dir-or-id> --fixture python_inventory
    python scripts/score_autodebug_run.py ~/.lie/auto-debug/runs/<id> \
        --ground-truth fixtures/autodebug/ground_truth/python_inventory.json --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNS_DIR = Path.home() / ".lie" / "auto-debug" / "runs"
DEFAULT_GROUND_TRUTH_DIR = REPO_ROOT / "fixtures" / "autodebug" / "ground_truth"

PROVEN_STATUSES = {"fixed", "proven_unfixed"}


def resolve_run_dir(value: str) -> Path:
    candidate = Path(value).expanduser()
    if candidate.is_dir() and (candidate / "run.json").is_file():
        return candidate.resolve()
    candidate = DEFAULT_RUNS_DIR / value
    if candidate.is_dir() and (candidate / "run.json").is_file():
        return candidate.resolve()
    raise SystemExit(f"Auto Debug run not found: {value}")


def resolve_ground_truth(fixture: str | None, path: str | None) -> Path:
    if path:
        ground = Path(path).expanduser()
        if not ground.is_file():
            raise SystemExit(f"Ground truth file not found: {ground}")
        return ground.resolve()
    if not fixture:
        raise SystemExit("Pass --fixture <name> or --ground-truth <file>")
    ground = DEFAULT_GROUND_TRUTH_DIR / f"{fixture}.json"
    if not ground.is_file():
        raise SystemExit(f"Ground truth file not found: {ground}")
    return ground.resolve()


def match_bug(
    candidate: dict[str, Any],
    bugs: list[dict[str, Any]],
    claimed: set[str],
) -> dict[str, Any] | None:
    path = str(candidate.get("file") or "").replace("\\", "/")
    try:
        line = int(candidate.get("line") or 0)
    except (TypeError, ValueError):
        line = 0
    best: tuple[int, dict[str, Any]] | None = None
    for bug in bugs:
        if bug.get("id") in claimed:
            continue
        if str(bug.get("file") or "") != path:
            continue
        tolerance = int(bug.get("line_tolerance") or 0)
        distance = abs(line - int(bug.get("line") or 0))
        if distance <= tolerance and (best is None or distance < best[0]):
            best = (distance, bug)
    return best[1] if best else None


def score(run: dict[str, Any], truth: dict[str, Any]) -> dict[str, Any]:
    bugs = list(truth.get("bugs") or [])
    candidates = list(run.get("candidates") or [])
    claimed: set[str] = set()
    details: list[dict[str, Any]] = []
    found_ids: set[str] = set()
    fixed_ids: set[str] = set()
    guess_matches: set[str] = set()
    proven_false_alarms: list[dict[str, Any]] = []
    guess_false_alarms: list[dict[str, Any]] = []

    for candidate in candidates:
        status = str(candidate.get("status") or "")
        item: dict[str, Any] = {
            "index": candidate.get("index"),
            "title": candidate.get("title"),
            "file": candidate.get("file"),
            "line": candidate.get("line"),
            "status": status,
            "reason": candidate.get("reason"),
        }
        if status in PROVEN_STATUSES:
            bug = match_bug(candidate, bugs, claimed)
            if bug:
                claimed.add(bug["id"])
                found_ids.add(bug["id"])
                if status == "fixed":
                    fixed_ids.add(bug["id"])
                item["matches_ground_truth"] = bug["id"]
            else:
                item["matches_ground_truth"] = None
                proven_false_alarms.append(item)
        elif status == "guess":
            available = [bug for bug in bugs if bug.get("id") not in guess_matches]
            bug = match_bug(candidate, available, set())
            if bug:
                guess_matches.add(bug["id"])
                item["matches_ground_truth"] = bug["id"]
            else:
                item["matches_ground_truth"] = None
                guess_false_alarms.append(item)
        else:
            bug = match_bug(candidate, bugs, set())
            item["matches_ground_truth"] = bug["id"] if bug else None
        details.append(item)

    missed = [bug for bug in bugs if bug.get("id") not in found_ids]
    return {
        "fixture": truth.get("fixture"),
        "run_id": run.get("run_id"),
        "status": run.get("status"),
        "stop_reason": run.get("stop_reason"),
        "model": run.get("model"),
        "adapter": (run.get("adapter") or {}).get("name"),
        "mode": run.get("mode") or "review",
        "goal": run.get("goal"),
        "untested": bool(run.get("untested")),
        "untested_reason": run.get("untested_reason"),
        "elapsed_seconds": run.get("elapsed_seconds"),
        "tokens": run.get("tokens") or {},
        "model_calls": run.get("model_calls"),
        "original_unchanged": run.get("original_unchanged"),
        "ground_truth_count": len(bugs),
        "found_count": len(found_ids),
        "fixed_count": len(fixed_ids),
        "proven_unfixed_count": len(found_ids - fixed_ids),
        "missed_ground_truth": [
            {
                "id": bug.get("id"),
                "file": bug.get("file"),
                "line": bug.get("line"),
                "title": bug.get("title"),
            }
            for bug in missed
        ],
        "guess_count": sum(1 for item in candidates if item.get("status") == "guess"),
        "guesses_matching_ground_truth": sorted(guess_matches),
        "guess_false_alarms": guess_false_alarms,
        "proven_false_alarms": proven_false_alarms,
        "ignored_candidates": list(run.get("ignored_candidates") or []),
        "candidates": details,
        "found_ids": sorted(found_ids),
        "fixed_ids": sorted(fixed_ids),
    }


def render_text(result: dict[str, Any]) -> str:
    tokens = result.get("tokens") or {}
    lines = [
        f"Auto Debug score: {result.get('run_id')} ({result.get('fixture')})",
        f"  Model/adapter: {result.get('model')} / {result.get('adapter')}",
        (
            f"  Run: status={result.get('status')} stop={result.get('stop_reason')} "
            f"elapsed={float(result.get('elapsed_seconds') or 0.0):.1f}s "
            f"tokens={int(tokens.get('total_tokens') or 0)} "
            f"calls={result.get('model_calls')}"
        ),
    ]
    if result.get("untested"):
        lines.append(
            "  Untested: yes — "
            + str(result.get("untested_reason") or "test command could not be run")
        )
    else:
        lines.append("  Untested: no")
    if result.get("mode") == "goal" or result.get("goal"):
        lines.append(f"  Goal mode: {result.get('goal') or '(no goal recorded)'}")
    lines.extend(
        [
            f"  Original fixture unchanged: {result.get('original_unchanged')}",
            (
                f"  Planted bugs found (proven): {result.get('found_count')}/"
                f"{result.get('ground_truth_count')} "
                f"(fixed {result.get('fixed_count')}, "
                f"proven-unfixed {result.get('proven_unfixed_count')})"
            ),
        ]
    )
    if result["found_ids"]:
        lines.append(f"  Found IDs: {', '.join(result['found_ids'])}")
    if result["missed_ground_truth"]:
        lines.append("  Missed ground truth:")
        for bug in result["missed_ground_truth"]:
            lines.append(
                f"    - {bug['id']} at {bug['file']}:{bug['line']} ({bug['title']})"
            )
    lines.append(
        f"  Guesses (unproven, not fixed): {result.get('guess_count')} "
        f"(matching truth {len(result.get('guesses_matching_ground_truth') or [])}, "
        f"false alarms {len(result.get('guess_false_alarms') or [])})"
    )
    for item in result.get("guess_false_alarms") or []:
        lines.append(
            f"    - guess false alarm: {item.get('file')}:{item.get('line')} "
            f"{item.get('title')} ({item.get('reason')})"
        )
    lines.append(
        f"  Proven false alarms: {len(result.get('proven_false_alarms') or [])}"
    )
    for item in result.get("proven_false_alarms") or []:
        lines.append(
            f"    - proven non-planted candidate: {item.get('file')}:{item.get('line')} "
            f"{item.get('title')} (status {item.get('status')})"
        )
    if result.get("ignored_candidates"):
        lines.append(f"  Ignored review candidates: {len(result['ignored_candidates'])}")
    lines.append("  Candidates:")
    for item in result.get("candidates") or []:
        match = item.get("matches_ground_truth") or "-"
        lines.append(
            f"    #{item.get('index')} {item.get('status')} {item.get('file')}:"
            f"{item.get('line')} -> {match} | {item.get('title')}"
            + (f" | {item.get('reason')}" if item.get("reason") else "")
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", help="Run directory or run ID under ~/.lie/auto-debug/runs")
    parser.add_argument("--fixture", help="Ground-truth fixture name")
    parser.add_argument("--ground-truth", help="Explicit ground-truth JSON path")
    parser.add_argument("--json", action="store_true", help="Print JSON score")
    args = parser.parse_args(argv)
    run_dir = resolve_run_dir(args.run)
    ground_path = resolve_ground_truth(args.fixture, args.ground_truth)
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    truth = json.loads(ground_path.read_text(encoding="utf-8"))
    result = score(run, truth)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(render_text(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
