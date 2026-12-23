# Independent Breaker Reviews and Decisions

This file records both independent read-only breaker rounds conducted during the `review/run3-v1` hardening cycle, along with our decision (fixed, already fixed, or rejected) and regression test coverage for every finding.

---

## Round 1 — Commit `1eb5a0c` (pre-generalization baseline)

- **Breaker 1 (Codex `gpt-6.2-sol`)**: [Breaker 1: codex review 1eb5a0c](t3-thread://v2/f6836769-e33a-4f86-bf82-abeaed89b253/thread:delegated-task:command%3Amcp%3A71641048-ab3b-4c41-88ee-90c0ee525605%3Adelegate-task%3A4c55a648-85a2-4fe2-8cbb-84c72b4a9f74)
- **Breaker 2 (Antigravity `gemini-helium-high`)**: [Breaker 2: antigravity review 1eb5a0c](t3-thread://v2/f6836769-e33a-4f86-bf82-abeaed89b253/thread:delegated-task:command%3Amcp%3A71641048-ab3b-4c41-88ee-90c0ee525605%3Adelegate-task%3A1145a824-ee59-4291-90a1-5df965d59ccf)

| # | Source | Severity | Finding | Decision | Commit / Test |
|---|---|---|---|---|---|
| 1 | B1/B2 | High | `validate_fix_outcome` accepts skipped proof or crashing exit with failing baseline | Fixed | `98dbbd1` (`tests/test_autodebug.py::test_validate_fix_outcome_rules`) |
| 2 | B1 | High | `current_baseline` not updated after merged fix (regression can return) | Fixed | `98dbbd1` (`test_engine_current_baseline_updates_after_fix_and_rejects_later_regression`) |
| 3 | B1/B2 | High | `validate_proof_outcome` attributes existing assertion failure / passing proof to proof | Fixed | `98dbbd1` (`test_validate_proof_outcome_rules`) |
| 4 | B1/B2 | High | `bench.py` edit filter allows overwriting `pytest.ini`, `frontend/package.json`, `vite.config.ts`, `tsconfig.json` | Fixed | `a577ba5` (`test_apply_edits_rejects_config_files_for_all_actions`) |
| 5 | B2 | High | `AutoDebugEngine.run()` marks crashed/interrupted runs as `completed` | Fixed | `98dbbd1` (`test_engine_marks_unexpected_crash_and_interrupt_honestly`) |
| 6 | B1 | Medium | `bench.py` `apply_edits` rollback misses partially written file on `OSError` | Fixed | `a577ba5` (`test_apply_edits_restores_partially_written_file_on_oserror`) |
| 7 | B1 | Medium | `AutoDebugEngine` creates run directory inside source before containment check | Fixed | `98dbbd1` (`test_engine_rejects_state_inside_source_without_creating_run_dir`) |
| 8 | B1 | Medium | `AutoDebugEngine` reports `no_bugs_found` when every review call fails | Fixed | `98dbbd1` (`test_engine_all_review_units_failed_marks_couldnt_check`) |
| 9 | B1 | Medium | Maven Surefire assertion failures treated as compilation errors | Fixed | `98dbbd1` (`adapters/java.py` + `tests/test_autodebug.py`) |
| 10 | B1 | Medium | Benchmark replacement reindent on 4-space anchor matching 8-space line | Verified already handled | Existing `_leading_inline_indent` / `_reindent_replacement` handles indented multi-line replacements |
| 11 | B1 | Medium | Benchmark accepts timed-out baseline when all four gate markers appear | Fixed | `a577ba5` (`test_run_task_rejects_timed_out_baseline`) |
| 12 | B1 | Medium | Shared `DockerSandbox` skips `docker rm -f` when client exited before `finally` | Fixed | `a577ba5` (`src/lie/sandbox.py`, verified by Breaker 2) |
| 13 | B2 | Medium | `ApexSandbox._run` cleanup `docker rm -f` omits `--config` after tempdir exit | Fixed | `a577ba5` (`test_apex_sandbox_cleanup_passes_config_and_runs_before_tempdir_exit`) |
| 14 | B2 | Medium | GitHub clone staging dir leaked when `copy_repository` fails | Fixed | `98dbbd1` (`try/finally: shutil.rmtree(staging, ignore_errors=True)`) |
| 15 | B2 | Medium | `ProtectedTestError` during `_fix_candidate` misclassified / leaves stale state | Fixed | `98dbbd1` (`test_engine_handles_protected_test_error_during_fix_phase`) |
| 16 | B2 | Medium | `AutoDebugSandbox` and `ApexSandbox` accept leading-`-` image names | Fixed | `98dbbd1`, `a577ba5` (`test_apex_sandbox_rejects_flag_like_image_names`) |
| 17 | B2 | Medium | `BLOCKED_SOURCE_NAMES` omits `.mjs`/`.js`/`.cjs`/`.mts` config variants | Fixed | `98dbbd1` (`BLOCKED_SOURCE_PATTERNS` in `engine.py`) |
| 18 | B2 | Low | `parse_gates` trusts in-band marker lines | Rejected for now (frozen image) | Changing marker format requires rebuilding the frozen `lie-apex-test:phase2-frozen` image; `VerifyResult.passed` still enforces aggregate exit status `0` |
| 19 | B2 | Low | `report.py` falsely says proof fails against latest attempted fix for non-test-failure attempts | Fixed | `98dbbd1` (`report.py`) |
| 20 | B1/B2 | Low | `max_bugs` caps guesses / emits `max_bugs_reached` before any bug is proven | Fixed | `98dbbd1` (`proven_count >= self.max_bugs`) |
| 21 | B2 | Low | `snapshot_tree_digest` misses symlinked directory retargeting | Fixed | `98dbbd1` (`test_snapshot_tree_digest_hashes_symlink_directories_without_following`) |
| 22 | B2 | Low | Negative exit / exit `137` handling; `build_apex_test_image.py` skips `.is_socket()` | Fixed | `98dbbd1`, `a577ba5` (`test_autodebug_sandbox_negative_exit_and_oom_not_timeout`, reused `lie.sandbox.docker_host`) |
| 23 | B2 | Low | `_whitespace_tolerant_replace` fails on EOF without trailing newline | Fixed | `a577ba5` (`test_whitespace_tolerant_replace_matches_eof_without_newline`) |

---

## Round 2 — Commit `a577ba5` (generalized Auto Debug + Round 1 fixes)

- **Breaker 1 (first attempt)**: [Breaker 1: codex review a577ba5](t3-thread://v2/f6836769-e33a-4f86-bf82-abeaed89b253/thread:delegated-task:command%3Amcp%3Ae1aa3327-98d5-4086-aac9-ebfea7917785%3Adelegate-task%3Aca6d291c-8ec9-4647-8a76-28589d6bcff9) — returned no findings (declined security-bypass wording). Re-run cleanly below as Breaker 1b.
- **Breaker 1b (Codex `gpt-6.2-sol`)**: [Breaker 1b: codex correctness review a577ba5](t3-thread://v2/f6836769-e33a-4f86-bf82-abeaed89b253/thread:delegated-task:command%3Amcp%3Ae1aa3327-98d5-4086-aac9-ebfea7917785%3Adelegate-task%3Ab96944e8-62bf-4796-950c-7f014e1790d9) — 12 actionable findings (3 High, 7 Medium, 2 Low).
- **Breaker 2 (Antigravity `gemini-helium-high`)**: [Breaker 2: antigravity review a577ba5](t3-thread://v2/f6836769-e33a-4f86-bf82-abeaed89b253/thread:delegated-task:command%3Amcp%3Ae1aa3327-98d5-4086-aac9-ebfea7917785%3Adelegate-task%3Aea77e65c-a908-4846-83e9-265423f1a774) — 17 actionable findings (2 High, 8 Medium, 7 Low).

### Decisions

| # | Source | Severity | Finding | Decision | Fix / Test |
|---|---|---|---|---|---|
| 1 | B1b | High | Fix verification accepts suite that dropped existing tests (`engine.py:540`) | Fixed | Require every `baseline.passed_tests` ID to appear in `observed` (`passed`/`failed`/`skipped`); tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 2 | B1b | High | Summary-only validation approves proof that never ran (`engine.py:448`) | Fixed | When `not analysis.passed_tests` and `baseline.passed_count is not None`, require `total_after > total_before`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 3 | B1b | High | Goal mode accepts failed proof evidence from exit `0` (`engine.py:486`) | Fixed | Always return `(False, "proof_passed")` when `result.returncode == 0`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 4 | B2 | High | Parent-directory symlink escape in `bench.py` `apply_edits` / `_read_existing_text` | Fixed | `_ensure_no_symlink_components` walks every component + `O_NOFOLLOW` on open/write; tested in `test_apply_edits_rejects_parent_symlink_and_case_bypass` |
| 5 | B2 | High | `GenericAdapter.read_errors` classifies virtually all failures as assertions | Fixed | Exclude failure header line; replace loose substrings with specific `_ASSERTION_RE`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 6 | B1b | Medium | Existing assertion failure regresses to setup `ERROR` and passes (`engine.py:557`) | Fixed | Reject any ID in `baseline.failed_tests` appearing in `analysis.error_tests`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 7 | B1b | Medium | Helper file `conftest.py` suppresses baseline bootstrapping (`engine.py:1004`) | Fixed | Keep helpers protected, check `has_real_test_files` excluding `conftest.py`/`spec_helper.rb`/`rails_helper.rb`/`__init__.py` |
| 8 | B1b | Medium | Interrupting verification leaves unverified files / pending edits (`engine.py:1221`, `3190`) | Fixed | `except BaseException: gitops.reset_clean` in `_bootstrap_baseline_tests` and reset on `interrupted`/`couldnt_check` in `_finish_run` |
| 9 | B1b | Medium | Rust adapter attributes assertion from wrong `stdout` block (`rust.py:111`) | Fixed | Parse `---- <name> stdout ----` blocks and attribute per named test; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 10 | B1b | Medium | GoogleTest footer creates phantom failing test ID `1` (`cpp.py:83`) | Fixed | Exclude numeric counts from `[  FAILED  ]` / `[       OK ]`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 11 | B1b | Medium | Surefire records one runtime error as multiple outcomes (`java.py:126`) | Fixed | Skip class-level summaries when method-level records exist; merge `[ERROR] Errors:` section; deduplicate `failed`/`errors`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 12 | B1b/B2 | Medium | `AutoDebugSandbox._run` skips `docker rm -f` on negative exit / abnormal exit before `finished=True` | Fixed | Move `finished = True` past error checks; cleanup when `failed_cleanup or not finished`; tested in `test_autodebug_sandbox_negative_exit_and_oom_not_timeout` |
| 13 | B2 | Medium | `project_config` / `AutoDebugSandbox` allow overriding protected container env vars | Fixed | Block `PATH`, `HOME`, `TMPDIR`, `TEMP`, `TMP`, `LANG`, `LC_ALL`, `IFS`, `ENV`, `BASH_ENV`, `SHELL`, `LD_*`, `DYLD_*`, `BASH_FUNC_*`, `PYTHONHOME`, `PYTHONSTARTUP`, `NODE_OPTIONS`, `RUBYOPT`, `PERL5*`, `GIT_*`; keep `PYTHONPATH` allowed for `PythonAdapter` and force `PYTHONDONTWRITEBYTECODE=1` in container |
| 14 | B2 | Medium | `commit_worktree` allowlist bypassed by Git rename detection (`bench.py:968`) | Fixed | Pass `--no-renames -z` to `git diff --cached --name-only`; tested in `test_commit_worktree_blocks_rename_from_outside_allowlist` |
| 15 | B2 | Medium | Case-sensitivity bypass for `blocked_dirs` and `bench_context.is_test_path` | Fixed | Compare `.casefold()` and compile `TEST_NAME_RE` with `re.IGNORECASE`; tested in `test_apply_edits_rejects_parent_symlink_and_case_bypass` |
| 16 | B2 | Medium | `GenericAdapter.is_test_path` misses real test files & blocks `latest.rb`/`apispec.rb` | Fixed | Anchor `_TEST_FILE_RE` on stems/separators/camelCase + `.t`/`.feature`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 17 | B2 | Medium | `load_project_config_file` follows symlinks without `O_NOFOLLOW` | Fixed | Open with `os.O_RDONLY | os.O_NOFOLLOW`, verify `S_ISREG` & size on fd; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 18 | B2 | Medium | `GenericAdapter.read_errors` counter spoofing & `phpunit_ok` override | Fixed | Line-anchor counter regexes; require `returncode == 0` and no `failed`/`errors` for `phpunit_ok`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 19 | B2 | Medium | `GenericAdapter.read_errors` `_SYNTAX_MARKERS` wipes genuine assertion failures | Fixed | Anchor `_SYNTAX_PATTERNS` to error-header lines; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 20 | B1b | Low | `report.py` says full suite passed when baseline failure remains (`report.py:141`) | Fixed | Check accepted fix attempt `returncode` and disclose preserved baseline failure(s); tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 21 | B1b/B2 | Low | `validate_project_config` accepts compound `source_suffixes` (`.foo.bar`) | Fixed | Remove `.` from `_SUFFIX_RE`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 22 | B2 | Low | `_whitespace_tolerant_replace` misses trailing spaces at EOF | Fixed | Regex `r"[ \t]*(?:\r?\n|\Z)"`; tested in `test_apply_edits_rejects_parent_symlink_and_case_bypass` |
| 23 | B2 | Low | `snapshot_tree_digest` unprotected `os.readlink` on file/dangling symlinks | Fixed | Wrap `os.readlink` in `try/except OSError` in `context.py:141` |
| 24 | B2 | Low | Non-finite timeout accepted by `AutoDebugSandbox` and `ApexSandbox` | Fixed | Check `math.isfinite(timeout) and timeout > 0`; tested in `test_apply_edits_rejects_parent_symlink_and_case_bypass` |
| 25 | B2 | Low | `GenericAdapter.read_errors` TAP `# SKIP` on `not ok`, no-hyphen TAP, 2-token `ERROR` | Fixed | Handled in `generic.py`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 26 | B2 | Low | `GenericAdapter` `t/` without Perl files & namespaced Rakefile `task :test` | Fixed | Require Perl files or `Makefile.PL`; anchor `^task\s+:(\w+)` at top level; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 27 | B2 | Low | `ConfiguredAdapter.proof_test_hint` ignores overridden `test_commands` | Fixed | Render `self.test_commands(root)` in `ConfiguredAdapter.proof_test_hint`; tested in `test_breaker2_regressions_parsers_config_and_validation` |
| 28 | B2 | Verified | `bench.py` partial-write rollback, image validation, `--config` cleanup, timed-out baseline rejection, `DockerSandbox` abnormal cleanup, `docker_host()` | Verified fixed | Confirmed by Breaker 2 on `a577ba5` |
