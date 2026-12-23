# Task registry

| ID | Owner | Dependencies | Status | Acceptance | Files and evidence |
|---|---|---|---|---|---|
| M0-R | Antigravity | None | Verified | Public source and architecture alternatives | docs/research/foundation.md |
| M1-M | OpenCode and Codex | M0-R | Verified | Structured local adapter and mock fixture | src/lie/model.py, tests/test_model.py, live qwen3 proposal |
| M1-C | Codex | M1-M | Verified | Isolated failing-to-passing repair and reviewable patch | Runtime, sandbox, CLI and Docker CI |
| M2-R | Codex | M1-C | Partial | Recovery, cancellation, pause, permissions and rollback | Runtime and journal, host and Docker tests. Rollback interface pending |
| M3-L | Antigravity and Codex | M1-C | Partial | Bounded AST context and persistent hybrid index | Retrieval and source CLI tests. Tree-sitter and persistent BM25 verified. Local hybrid vector ranking verified on the fixture. Large-repository accuracy benchmarks pending |
| M3-M | Antigravity and Codex | None | Verified | Explicitly scoped CRUD, expiry and export | Memory store and CLI tests |
| M4 | Codex | M1-M | Partial | Local fallback and opted-in hosted requests with budgets | Gateway and adapter contract tests. No live hosted verification |
| M5 | Antigravity and Codex | M2-R | Partial | Dependency-aware orchestration | Task graph and Docker fixture. Advisory independent review added. Automated specialist assignment and artifacts pending |
| M6 | Antigravity and Codex | M3-M | Partial | Retrieved source, line evidence and report | Research store, CLI and live docs excerpt |
| M7 | Codex | M2-R | Partial | Real event-driven workspace with approvals | Loopback FastAPI, React and Playwright CI |
| M8 | Unassigned | M7 | Planned | Native packaged desktop runtime | Tauri toolchain required |
| M9 | Codex | M3-L | Partial | Permission-scoped MCP extension | Real stdio search client test. Plugin and scheduler pending |
| M10 | Unassigned | M8 | Planned | Comparative benchmarks and release audit | Smoke measurements recorded |
| COLLAB | Codex | M0-R | Verified | Independent checkouts from one commit for separate AI apps | Duplicator tests and local two-copy demonstration |
| RS-MAP | OpenCode | M1-C, M7 | Verified | Whole-repo map, cached per-module local summaries, summary-guided full-file reads, explicit read/skipped report in study API and UI; verified on Apex | `src/lie/study.py`, `src/lie/study_cache.py`, `src/lie/api.py`, `desktop/src/main.tsx`, `desktop/src/workspace.css`, `desktop/tests/workspace.spec.ts`, `tests/test_study.py`, `tests/test_api.py`. Live Apex: 172 seen, 138 mapped into 20 modules, 6 read in full, 166 skipped; first run 213s (22 calls), cached UI rerun 42.4s (2 calls). `ruff` clean; 191 Python tests + 90 subtests passed, 4 skipped; desktop build and 2 non-Docker Playwright tests passed locally; Linux CI run 51258822231 passed Docker tests, build and all 3 Playwright tests. |
| BENCH-P1 | OpenCode | M1-C | Verified | Local Docker repair runtime on macOS user-space and recorded Apex baseline for the benchmark | `src/lie/sandbox.py`, `src/lie/doctor.py`, `tests/test_runtime.py`, `BENCHMARK.md`. Colima 0.10.3/Lima 2.3.1/Docker CLI 29.10.2 (checksum-verified), Docker server 29.5.2, pinned image probe with `--network=none`. `lie doctor` → `repair_ready: true`; `ruff` clean; 203 Python tests + 90 subtests passed; desktop build passed; 3 Playwright tests passed (with `TMPDIR` under `$HOME`); fixture Docker repair smoke run produced `+    return a + b` and `Ran 2 tests ... OK`. Apex baseline: 28 pytest passed, 2 vitest passed, frontend build passed, zero existing failures. |
