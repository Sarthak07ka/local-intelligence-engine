"""Human-readable Auto Debug report generation."""

from __future__ import annotations

from typing import Any

from .engine import format_duration


def _cell(value: Any, limit: int = 90) -> str:
    text = " ".join(str(value if value is not None else "").split())
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return text.replace("|", "\\|")


def _attempt_reason(attempt: dict[str, Any]) -> str:
    reason = attempt.get("reason") or attempt.get("status") or "failed"
    error = attempt.get("error")
    if error:
        reason = f"{reason}: {error}"
    return str(reason)


def build_report(run: dict[str, Any]) -> str:
    candidates = run.get("candidates") or []
    proven = [
        item
        for item in candidates
        if item.get("status") in {"fixed", "proven_unfixed"}
    ]
    fixed = [item for item in candidates if item.get("status") == "fixed"]
    unfixed = [item for item in candidates if item.get("status") == "proven_unfixed"]
    guesses = [item for item in candidates if item.get("status") == "guess"]
    not_checked = [item for item in candidates if item.get("status") == "not_checked"]
    baseline = run.get("baseline") or {}
    review = run.get("review") or {}
    inventory = run.get("inventory") or {}
    copy_info = run.get("copy") or {}
    tokens = run.get("tokens") or {}
    limits = run.get("limits") or {}
    adapter = run.get("adapter") or {}
    summary = run.get("summary") or {}

    lines: list[str] = []
    lines.append(f"# Auto Debug Report: {run.get('run_id', '(unknown)')}")
    lines.append("")
    lines.append(f"- **Status:** {run.get('status', 'unknown')}")
    if run.get("untested"):
        lines.append(
            f"- **Untested:** yes — {_cell(run.get('untested_reason') or baseline.get('error') or 'test command could not be run', 400)}"
        )
    if run.get("mode") == "goal":
        lines.append(
            f"- **Goal mode:** {_cell(run.get('goal') or '(no goal recorded)', 400)}"
        )
    lines.append(f"- **Stop reason:** {run.get('stop_reason') or 'none'}")
    lines.append(f"- **Model:** `{run.get('model', '')}`")
    lines.append(f"- **Adapter:** {adapter.get('display_name', 'unknown')} ({adapter.get('framework', '')})")
    if adapter.get("build_system"):
        lines.append(f"- **Build system:** {adapter.get('build_system')}")
    lines.append(f"- **Result:** {len(proven)} proven ({len(fixed)} fixed, {len(unfixed)} unfixed), {len(guesses)} unproven guesses, {len(not_checked)} not checked")
    lines.append(f"- **Elapsed:** {float(run.get('elapsed_seconds') or 0.0):.1f}s ({format_duration(run.get('elapsed_seconds'))})")
    lines.append(
        f"- **Tokens:** {int(tokens.get('total_tokens') or 0)} / {int(tokens.get('limit') or limits.get('max_tokens') or 0)}"
        f" (prompt {int(tokens.get('prompt_tokens') or 0)}, completion {int(tokens.get('completion_tokens') or 0)})"
    )
    lines.append(f"- **Model calls:** {int(run.get('model_calls') or 0)}")
    lines.append("")

    lines.append("## What was wrong")
    lines.append("")
    if proven:
        for item in proven:
            lines.append(
                f"- **Bug {int(item.get('index', 0)):02d} — {item.get('title', '')}** "
                f"(`{item.get('file', '')}:{item.get('line', '')}`, confidence {item.get('confidence', 'medium')})"
            )
            description = str(item.get("description", "")).strip()
            if description:
                lines.append(f"  - {description}")
            lines.append(f"  - Status: {item.get('status')}")
    else:
        lines.append("No proven bugs.")
    lines.append("")

    lines.append("## What got fixed")
    lines.append("")
    if fixed:
        for item in fixed:
            lines.append(
                f"- **Bug {int(item.get('index', 0)):02d} — {item.get('title', '')}** "
                f"(`{item.get('file', '')}:{item.get('line', '')}`); branch `{item.get('branch', '')}`; "
                f"fix commit `{item.get('fix_commit', '')}`"
            )
    else:
        lines.append("No bugs were fixed.")
    lines.append("")

    lines.append("## Proof")
    lines.append("")
    if proven:
        for item in proven:
            is_fixed = item.get("status") == "fixed"
            proof_attempts = item.get("proof_attempts") or []
            valid = next(
                (attempt for attempt in proof_attempts if attempt.get("status") == "valid"),
                None,
            )
            valid_analysis = (
                ((valid or {}).get("result") or {}).get("analysis") or {}
            )
            if valid_analysis.get("syntax_or_import_error"):
                failure_kind = (
                    "failed on the original code because the requested functionality "
                    "is missing or does not compile"
                )
            else:
                failure_kind = "failed on the original code (assertion failure)"
            outcome = (
                f"{failure_kind}, then passed after the fix"
                if is_fixed
                else f"{failure_kind}; no attempted fix passed verification"
            )
            lines.append(
                f"- **Bug {int(item.get('index', 0)):02d}** proof test `{item.get('proof_test_path', '')}` "
                f"{outcome}; "
                f"branch `{item.get('branch', '')}`, proof commit `{item.get('proof_commit', '')}`"
            )
            if valid:
                failure_summary = valid_analysis.get("summary") or item.get(
                    "proof_failure_summary"
                )
                if failure_summary:
                    lines.append(f"  - Failing proof result: {failure_summary}")
                failed_ids = valid_analysis.get("failed_tests") or valid_analysis.get(
                    "error_tests"
                ) or []
                if failed_ids:
                    lines.append(f"  - Failing test IDs: {', '.join(str(x) for x in failed_ids[:5])}")
            if item.get("status") == "fixed":
                passed_fix = next(
                    (
                        att
                        for att in reversed(item.get("fix_attempts") or [])
                        if att.get("status") == "passed"
                    ),
                    None,
                )
                fix_res = (passed_fix or {}).get("result") or {}
                fix_code = fix_res.get("returncode")
                if fix_code is not None and int(fix_code) != 0:
                    lines.append(
                        f"  - Verification after fix: proof test passed with no new failures "
                        f"(preserved existing baseline failure(s); exit {fix_code})."
                    )
                else:
                    lines.append(
                        "  - Verification after fix: full test suite passed with no new failures."
                    )
            elif item.get("fix_attempts"):
                lines.append("  - No attempted fix passed verification; the proof test and full suite did not pass after any fix attempt.")
            else:
                lines.append("  - Fix verification: not completed (see What failed).")
    else:
        lines.append("No new proof test failed against the original code.")
    lines.append("")

    lines.append("## What failed")
    lines.append("")
    failed_any = False
    for item in unfixed:
        failed_any = True
        lines.append(
            f"- **Bug {int(item.get('index', 0)):02d} — {item.get('title', '')}** was proven by "
            f"`{item.get('proof_test_path', '')}` but not fixed: {item.get('reason') or 'fix attempts exhausted'}"
        )
        attempts = item.get("fix_attempts") or []
        if attempts:
            lines.append(
                "  - Fix attempts: "
                + "; ".join(
                    f"#{attempt.get('attempt')} {_cell(_attempt_reason(attempt), 140)}"
                    for attempt in attempts
                )
            )
    for item in guesses:
        failed_any = True
        lines.append(
            f"- **Bug {int(item.get('index', 0)):02d} — {item.get('title', '')}** is an unproven guess "
            f"(unconfirmed): {item.get('reason') or 'no failing proof test verified'}"
        )
        attempts = item.get("proof_attempts") or []
        if attempts:
            lines.append(
                "  - Proof attempts: "
                + "; ".join(
                    f"#{attempt.get('attempt')} {_cell(_attempt_reason(attempt), 140)}"
                    for attempt in attempts
                )
            )
    for item in not_checked:
        failed_any = True
        lines.append(
            f"- **Bug {int(item.get('index', 0)):02d} — {item.get('title', '')}** was not checked: "
            f"{item.get('reason') or 'run stopped'}"
        )
    for item in run.get("ignored_candidates") or []:
        failed_any = True
        lines.append(
            f"- Ignored review candidate at `{item.get('file', '')}:{item.get('line', '')}` "
            f"({_cell(item.get('title', ''), 60)}): {item.get('reason', '')}"
        )
    for unit in review.get("units") or []:
        if unit.get("status") == "failed":
            failed_any = True
            lines.append(
                f"- Review unit {unit.get('unit_index')} (`{unit.get('module')}`) failed: "
                f"{unit.get('reason') or 'no valid response'}"
            )
    baseline_analysis = baseline.get("analysis") or {}
    baseline_failures = list(baseline_analysis.get("failed_tests") or []) + list(
        baseline_analysis.get("error_tests") or []
    )
    if baseline_failures:
        failed_any = True
        lines.append(
            f"- Existing failures in the baseline test run (recorded, not caused by Auto Debug): "
            f"{', '.join(baseline_failures[:10])}"
        )
    if baseline.get("ran") is False:
        failed_any = True
        lines.append(f"- Baseline test run did not complete: {baseline.get('reason', 'unavailable')}")
    if not failed_any:
        lines.append("No failures or guesses to report.")
    lines.append("")

    lines.append("## What it couldn't check")
    lines.append("")
    gaps: list[str] = []
    if run.get("status") == "couldnt_check":
        gaps.append(f"Run verification could not complete (stop reason: {run.get('stop_reason') or 'unknown'}).")
    if run.get("status") == "untested" or run.get("untested"):
        gaps.append(
            "Run marked untested: "
            + str(
                run.get("untested_reason")
                or baseline.get("error")
                or baseline.get("reason")
                or "project test command could not be run"
            )
        )
    if baseline.get("ran") is False:
        detail = baseline.get("error") or baseline.get("reason") or "baseline not run"
        gaps.append(f"Baseline tests were not run or did not finish: {detail}")
    if baseline.get("timed_out"):
        gaps.append("Baseline test run timed out; test results are incomplete.")
    if run.get("stop_reason") in {"max_seconds", "max_tokens"}:
        gaps.append(f"Stopped at the configured {run.get('stop_reason')} limit; remaining work was not checked.")
    for item in not_checked:
        gaps.append(
            f"Candidate bug {int(item.get('index', 0)):02d} at `{item.get('file', '')}:{item.get('line', '')}`: "
            f"{item.get('reason') or 'not checked'}"
        )
    for unit in review.get("units") or []:
        if unit.get("status") in {"not_checked", "failed"}:
            gaps.append(
                f"Review unit {unit.get('unit_index')} (`{unit.get('module')}`): {unit.get('status')}"
                + (f" — {unit.get('reason')}" if unit.get("reason") else "")
            )
    skipped_copy = copy_info.get("skipped") or []
    skipped_inventory = inventory.get("skipped") or []
    if skipped_copy:
        preview = "; ".join(f"{entry.get('path')} ({entry.get('reason')})" for entry in skipped_copy[:12])
        more = f" (+{len(skipped_copy) - 12} more)" if len(skipped_copy) > 12 else ""
        gaps.append(f"Not copied from source ({len(skipped_copy)}): {preview}{more}")
    if skipped_inventory:
        preview = "; ".join(f"{entry.get('path')} ({entry.get('reason')})" for entry in skipped_inventory[:12])
        more = f" (+{len(skipped_inventory) - 12} more)" if len(skipped_inventory) > 12 else ""
        gaps.append(f"Not read for review ({len(skipped_inventory)}): {preview}{more}")
    sandbox_info = run.get("sandbox") or {}
    if sandbox_info.get("allow_install") is False:
        gaps.append(
            "Dependency installation was not run (it requires explicit --allow-install approval; no downloads were made)."
        )
    if run.get("final_protection_error"):
        gaps.append(f"Final test-protection check error: {run['final_protection_error']}")
    if gaps:
        for gap in gaps:
            lines.append(f"- {gap}")
    else:
        lines.append("No unchecked gaps were recorded.")
    lines.append("")

    lines.append("## Tokens and time")
    lines.append("")
    lines.append(f"- Elapsed time: {float(run.get('elapsed_seconds') or 0.0):.3f}s ({format_duration(run.get('elapsed_seconds'))}) of limit {float(limits.get('max_seconds') or 0.0):.1f}s")
    lines.append(
        f"- Tokens: prompt {int(tokens.get('prompt_tokens') or 0)}, completion {int(tokens.get('completion_tokens') or 0)}, "
        f"total {int(tokens.get('total_tokens') or 0)} of limit {int(tokens.get('limit') or limits.get('max_tokens') or 0)}"
    )
    lines.append(f"- Model calls: {int(run.get('model_calls') or 0)}")
    lines.append(f"- Limits: max_bugs={limits.get('max_bugs')}, max_seconds={limits.get('max_seconds')}, max_tokens={limits.get('max_tokens')}, proof_attempts={limits.get('proof_attempts')}, fix_attempts={limits.get('fix_attempts')}")
    lines.append("")

    lines.append("## Project configuration")
    lines.append("")
    config = run.get("project_config") or {}
    if config:
        if run.get("project_config_file"):
            lines.append(f"- Generated config: `{run.get('project_config_file')}`")
        lines.append(
            f"- Language: {config.get('language', '')}; adapter: {config.get('adapter', '')}; "
            f"framework: {config.get('framework', '')}; build system: {config.get('build_system', '')}"
        )
        lines.append(f"- Image: `{config.get('image', run.get('image', ''))}`")
        for key in ("install_commands", "build_commands", "test_commands"):
            commands = config.get(key) or []
            lines.append(
                f"- {key.replace('_', ' ').capitalize()}: "
                + (", ".join(f"`{command}`" for command in commands) or "(none)")
            )
        env_keys = sorted((config.get("environment") or {}).keys())
        lines.append(
            "- Environment overrides: " + (", ".join(env_keys) if env_keys else "(none)")
        )
        suffixes = config.get("source_suffixes") or []
        if suffixes:
            lines.append(f"- Source suffixes: {', '.join(str(item) for item in suffixes)}")
    else:
        lines.append("- No generated project config was recorded for this run.")
    lines.append("")

    lines.append("## Baseline")
    lines.append("")
    baseline_tests = run.get("baseline_tests")
    if isinstance(baseline_tests, dict):
        status = baseline_tests.get("status", "unknown")
        files = baseline_tests.get("files") or []
        if status == "created":
            lines.append(
                f"- Baseline tests were created before review: {', '.join(files)} "
                f"(commit `{baseline_tests.get('commit', '')}`)."
            )
        else:
            lines.append(
                "- Baseline tests were not created"
                + (f": {baseline_tests.get('reason')}" if baseline_tests.get("reason") else ".")
            )
            attempts = baseline_tests.get("attempts") or []
            if attempts:
                lines.append(
                    "  - Baseline test creation attempts: "
                    + "; ".join(
                        f"#{attempt.get('attempt')} {_cell(_attempt_reason(attempt), 140)}"
                        for attempt in attempts
                    )
                )
    if baseline.get("ran"):
        commands = " ; ".join(f"`{command}`" for command in baseline.get("commands") or [])
        lines.append(f"- Image: `{run.get('image', '')}`")
        if commands:
            lines.append(f"- Commands: {commands}")
        lines.append(
            f"- Result: returncode={baseline.get('returncode')}, timed_out={baseline.get('timed_out')}, "
            f"elapsed={float(baseline.get('elapsed_seconds') or 0.0):.2f}s"
        )
        lines.append(
            f"- Counts: passed={baseline_analysis.get('passed_count')}, failed={baseline_analysis.get('failed_count')}, "
            f"errors={baseline_analysis.get('error_count')}"
        )
        if baseline_analysis.get("summary"):
            lines.append(f"- Summary: {baseline_analysis.get('summary')}")
        if baseline_failures:
            lines.append(f"- Existing failing tests: {', '.join(baseline_failures[:10])}")
    else:
        if baseline.get("reason") == "untested":
            lines.append("- Baseline not run: project marked untested.")
        else:
            lines.append(f"- Baseline not completed: {baseline.get('reason') or 'unknown'}")
        if baseline.get("error"):
            lines.append(f"- Error: {baseline.get('error')}")
    current_baseline = run.get("current_baseline")
    if isinstance(current_baseline, dict) and current_baseline.get("ran"):
        current_analysis = current_baseline.get("analysis") or {}
        lines.append(
            f"- Current baseline after verified fix commit `{current_baseline.get('fix_commit', '')}`: "
            f"returncode={current_baseline.get('returncode')}, "
            f"passed={current_analysis.get('passed_count')}, failed={current_analysis.get('failed_count')}, "
            f"errors={current_analysis.get('error_count')}"
        )
        if current_analysis.get("summary"):
            lines.append(f"  - Summary: {current_analysis.get('summary')}")
    lines.append("")

    lines.append("## Repository review and skipped files")
    lines.append("")
    source_kind = run.get("source_kind")
    if source_kind == "github":
        lines.append(f"- Source: public GitHub repository `{run.get('source', '')}` (cloned into a private copy)")
    else:
        lines.append(f"- Source: local folder `{run.get('source', '')}` (copied into a private copy; original never edited)")
    if run.get("original_unchanged") is not None:
        lines.append(
            f"- Original folder unchanged: {run.get('original_unchanged')} "
            f"(before `{str(run.get('original_digest_before') or '')[:16]}...`, after `{str(run.get('original_digest_after') or '')[:16]}...`)"
        )
    lines.append(
        f"- Copied: {copy_info.get('copied_count', 0)} files, {copy_info.get('total_bytes', 0)} bytes; "
        f"skipped {len(skipped_copy)} entries"
    )
    lines.append(
        f"- Read for review: {inventory.get('read_count', 0)} files, {inventory.get('read_bytes', 0)} bytes, "
        f"{inventory.get('read_chunks', 0)} verified chunks, coverage_verified={inventory.get('coverage_verified')}"
    )
    lines.append(
        f"- Review units: {review.get('reviewed_count', 0)} reviewed / {review.get('unit_count', 0)} total, "
        f"{review.get('failed_count', 0)} failed; modules: {', '.join(review.get('modules') or []) or '(none)'}"
    )
    if skipped_copy or skipped_inventory:
        lines.append("- Skipped paths:")
        for entry in skipped_copy[:20]:
            lines.append(f"  - copy `{entry.get('path')}`: {entry.get('reason')}")
        if len(skipped_copy) > 20:
            lines.append(f"  - ... {len(skipped_copy) - 20} more copy-skipped entries")
        for entry in skipped_inventory[:20]:
            lines.append(f"  - read `{entry.get('path')}`: {entry.get('reason')}")
        if len(skipped_inventory) > 20:
            lines.append(f"  - ... {len(skipped_inventory) - 20} more read-skipped entries")
    else:
        lines.append("- Skipped paths: none")
    lines.append("")

    lines.append("## Candidates")
    lines.append("")
    if candidates:
        lines.append("| # | Status | Location | Title | Proof test | Fix commit | Reason |")
        lines.append("|---|---|---|---|---|---|---|")
        for item in candidates:
            lines.append(
                f"| {int(item.get('index', 0)):02d} | {_cell(item.get('status', ''), 30)} | "
                f"`{_cell(item.get('file', ''), 45)}:{item.get('line', '')}` | {_cell(item.get('title', ''), 60)} | "
                f"`{_cell(item.get('proof_test_path') or '', 50)}` | "
                f"`{_cell(item.get('fix_commit') or '', 14)}` | {_cell(item.get('reason') or '', 70)} |"
            )
    else:
        lines.append(f"No candidate bugs were selected. Summary: {summary}")
    lines.append("")

    lines.append("## Artifacts")
    lines.append("")
    lines.append("- Run state: `run.json`")
    lines.append("- Report: `report.md`")
    lines.append("- Events: `events.jsonl`")
    lines.append("- Model calls: `calls.jsonl`")
    if run.get("project_config_file"):
        lines.append(f"- Generated project config: `{run.get('project_config_file')}`")
    if review.get("unit_count"):
        lines.append("- Review units: `review.jsonl`")
    lines.append("")
    return "\n".join(lines)
