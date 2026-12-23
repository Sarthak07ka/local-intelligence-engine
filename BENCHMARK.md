# Local Engineering Agent Benchmark

Goal: reach a **10/10 local engineering agent** on this Mac — one sentence in, working and proven changes on the real Apex Intelligence project, with a recorded pass/fail benchmark. Target for the benchmark run: **8/10 unaided passes**.

Rules for every phase:

- Never edit or weaken a test to make a task pass. A task passes only when its pass test fails before the fix and passes after it without changing the pass test.
- Never push, merge, delete repositories, or change GitHub settings without asking. All benchmark commits are local until approved.
- No secrets in code, tests, docs, or logs. No paid API calls. Keep the deliberately broken calculator fixture and its tests separate from the host suite.
- Never claim something works without showing the command output. Stop after each phase and explain it in five simple lines.
- Record time, input/output tokens where available, model, and whether any part needed help by hand (or another AI). Only the engine's own unaided work counts as an unaided pass.

---

## Phase 1 — Environment and Apex baseline (complete)

Recorded 2026-12-23 on macOS arm64, Python 3.12.7.

### Local Docker runtime

The host had no Docker daemon. A user-space stack was installed under `~/.local` (no Docker Desktop, no Homebrew, no admin password):

| Component | Version / location |
|---|---|
| Lima | 2.3.1, `~/.local/opt/lima-2.3.1` (wrapper `~/.local/bin/limactl`) |
| Colima | 0.10.3, `~/.local/opt/colima-0.10.3` (symlink `~/.local/bin/colima`) |
| Docker CLI + buildx | 29.10.2 + buildx v0.39.1 (checksum-verified) |
| Docker server | 29.5.2 in the Colima VM (`vz` + Virtualization.Framework, virtiofs) |
| Active socket | `unix:///Users/sarthakkanodia/.colima/default/docker.sock` |
| Pinned test image | `python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14`, pulled and run once with `--network=none` |

Installed during Phase 1 setup: Lima, Colima, Docker CLI/buildx, and the Apex Python virtualenv and frontend `node_modules` (needed for the baseline). The instruction to ask before installing anything arrived around this setup; no further installs are planned and permission will be requested before any additional install.

### Engine changes for local Docker

- [`src/lie/sandbox.py`](src/lie/sandbox.py): resolves the Docker host in order — explicit unix `DOCKER_HOST`, `/var/run/docker.sock`, active Docker context endpoint (falling back to the default user Docker config if a custom `DOCKER_CONFIG` has no usable socket). TCP/remote endpoints are rejected. `run_tests` uses the resolved socket and raises `SandboxError("Docker socket is unavailable; start Docker or set DOCKER_HOST")` if none is available.
- [`src/lie/doctor.py`](src/lie/doctor.py): reports `docker_host`, validates that it is a local unix socket, and probes the pinned image.
- [`tests/test_runtime.py`](tests/test_runtime.py): 8 new tests for explicit unix `DOCKER_HOST`, TCP ignored by default, context resolution, `DOCKER_CONFIG` fallback, remote/missing context rejection, missing socket error, and doctor behavior.
- Docs updated: [`README.md`](README.md), [`SECURITY.md`](SECURITY.md), [`KNOWN_ISSUES.md`](KNOWN_ISSUES.md), [`PROGRESS.md`](PROGRESS.md), [`TASKS.md`](TASKS.md), [`HANDOFF.md`](HANDOFF.md), [`CHANGELOG.md`](CHANGELOG.md).

### Verification output

Commands run from the engine repository unless noted. `TMPDIR` is set under `$HOME` because Colima shares `$HOME` by default (see Limitations).

```text
$ export PATH="$HOME/.local/bin:$PATH"
$ .venv/bin/lie doctor
{
  "architecture": "arm64",
  "python": "3.12.7",
  "sqlite": "3.45.3",
  "fts5": true,
  "git_cli": true,
  "ollama_cli": true,
  "docker_cli": true,
  "docker_host": "unix:///Users/sarthakkanodia/.colima/default/docker.sock",
  "docker_socket": true,
  "docker_test_image": true,
  "repair_ready": true
}

$ .venv/bin/ruff check .
All checks passed!

$ TMPDIR="$HOME/.cache/lie-pytest-tmp" .venv/bin/pytest -q
203 passed, 1 warning, 90 subtests passed in 27.65s

$ npm --prefix desktop run build
✓ 28 modules transformed.
✓ built in 259ms

$ TMPDIR="$HOME/.cache/lie-pytest-tmp" PATH="$PWD/.venv/bin:$PATH" npm --prefix desktop test
  3 passed (3.3s)
```

The 3 Playwright tests include a real Docker repair run in the desktop workspace: `runs a Docker repair, reviews evidence and approves a patch`.

Docker repair smoke run against the deliberately broken fixture:

```text
$ TMPDIR="$HOME/.cache/lie-pytest-tmp" .venv/bin/lie --state "$HOME/.cache/lie-smoke-state" debug fixtures/calculator "Repair addition" --fixture-model
{
  "result": {
    "state": "awaiting_approval",
    ...
    "output": "...\nRan 2 tests in 0.000s\n\nOK\n",
  }
}
--- a/calculator.py
+++ b/calculator.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a - b
+    return a + b
```

### Real Apex baseline

Repository: `/Users/sarthakkanodia/.lie-workspaces/apex-intelligence`, branch `main`, clean at `59f474d`.

```text
$ .venv/bin/python -m pytest -q
28 passed, 14 warnings in 6.07s

$ npm --prefix frontend test
Test Files  1 passed (1)
     Tests  2 passed (2)

$ npm --prefix frontend run build
✓ 1607 modules transformed.
✓ built in 521ms
```

**Existing failures: 0.** The baseline is green; all 10 benchmark tasks are new work on top of it. Host-only note: a direct `import lightgbm` fails locally because `libomp.dylib` is missing; the backend code and tests exercised here do not use lightgbm/xgboost. Static Repository Study remains honest that its tests were not run.

Apex's pytest fixture in `backend/tests/conftest.py` isolates `data/` and `registry/` to a temporary directory and checks production file hashes around the session, so running the baseline does not modify production data; `git status` remained clean after the runs above.

### Limitations discovered

- Colima shares only `$HOME` by default. macOS pytest/Node temp directories under `/private/var/folders` cannot be bind-mounted into containers. Run Docker-dependent tests with `TMPDIR="$HOME/.cache/lie-pytest-tmp"` (or another directory under `$HOME`), and keep `lie` state under `$HOME`.
- The engine resolves only local unix sockets. TCP and remote `DOCKER_HOST` endpoints are intentionally not used for test execution.

---

## Phase 2 — Ten real Apex tasks (FROZEN)

Status: **FROZEN on explicit user approval (2026-12-23).** The table below is the approved list; its hash is recorded under "Freeze record". Ten new pass-test files were written on a local Apex branch, each was run against the untouched baseline and failed for the expected reason, and the existing Apex suite/build remained green. No Apex fix has been written; Phase 3 builds the engine that must produce every fix unaided.

Selection: 4 bugs, 4 small features, 2 harder tasks (Google Sign-In and live alert acknowledgement). All are grounded in gaps in the current Apex code and can be proven without paid APIs or real credentials.

### Bug fixes

| ID | Task | Target files | Pass test (written before fix) | Why it fails on baseline |
|---|---|---|---|---|
| **B1** | Query summary is computed from the page instead of all filtered rows for `overtakes` and `incidents`; `encounters` already counts the full filtered set. | `backend/apex/research/query_builder.py` | `backend/tests/test_bench_b1_query_summary.py`: seed 3 filtered overtakes (2 genuine, ordered so a 2-row page has only 1 genuine) and 3 filtered incidents; request `limit=2`. Assert `rows` length 2, overtakes `summary.sample_size == 3` and `genuine_count == 2`, incidents `summary.sample_size == 3`. | Current code returns `len(rows)` / sums only page rows: 2 and 1 for overtakes, 2 for incidents. |
| **B2** | `ResearchQueryBuilder.execute_query` treats every unknown dataset as `incidents` instead of rejecting it. | `backend/apex/research/query_builder.py` | `backend/tests/test_bench_b2_dataset_validation.py`: on a temp seeded DuckDB, assert `execute_query(dataset="bogus")` raises `ValueError`; also assert the API still returns 422 for an invalid dataset. | Current engine's `else` branch silently runs the incidents query and returns dataset `incidents`. |
| **B3** | Frontend API client does not normalize a trailing slash in `VITE_API_URL`, producing `//` in REST and WebSocket URLs. | `frontend/src/api/client.ts` | `frontend/src/api/client.benchmark.test.ts`: stub `VITE_API_URL="http://api.example.test/api/v1/"`, reset modules, stub `fetch`, import client; assert `apiGet("/research/findings")` calls `http://api.example.test/api/v1/research/findings` and `getLiveWsUrl()` is `ws://api.example.test/api/v1/live/ws`. | Current template concatenation yields `.../api/v1//research/findings` and `.../api/v1//live/ws`. |
| **B4** | `OpenF1LiveProvider.get_session_metadata` recurses without bound on persistent 401/403 when `token_refresh_fn` returns a token. | `backend/apex/live/providers.py` | `backend/tests/test_bench_b4_auth_recursion.py`: fake client raises `httpx.HTTPStatusError` 401 twice; `token_refresh_fn` always returns `"fresh-token"`. Assert `get_session_metadata()` returns `{}` without `RecursionError`, refreshes at most once (`_auth_refresh_attempts == 1`), and records `_last_error == "HTTP 401"` with `_auth_expired is True`. | Current code calls `attempt_auth_recovery()` then recurses forever until `RecursionError`. |

### Small features

| ID | Task | Target files | Pass test (written before fix) | Why it fails on baseline |
|---|---|---|---|---|
| **F1** | Fetch a single research finding by ID with decoded JSON fields and a proper 404. | `backend/apex/db/sqlite_store.py`, `backend/apex/api/routers/predictive_research.py` | `backend/tests/test_bench_f1_finding_detail.py`: seed a finding through SQLite, `GET /api/v1/research/findings/{id}` returns 200 with matching decoded fields (`results` as dict, `supporting_evidence` as list); unknown ID returns 404. | Only list and graph endpoints exist; `GET .../{id}` returns 404 for existing findings. |
| **F2** | Delete a saved observatory workspace by ID (SQLite delete + API), with 404 for unknown IDs. | `backend/apex/db/sqlite_store.py`, `backend/apex/api/routers/predictive_research.py` | `backend/tests/test_bench_f2_workspace_delete.py`: save two workspaces via `POST /api/v1/observatory/workspaces`, `DELETE /api/v1/observatory/workspaces/{id}` returns 200 `{"deleted": true, "workspace_id": id}`, list no longer contains it; deleting the same ID again returns 404. | No `delete_workspace` method or DELETE route; baseline returns 405/404 and cannot remove saved workspaces. |
| **F3** | Driver history endpoint accepts optional `season` and `limit` filters instead of always returning all profiles and a hardcoded 40 races. | `backend/apex/api/routers/intelligence_sim.py` | `backend/tests/test_bench_f3_driver_history.py`: seed profiles/results across 2023 and 2024; `GET /api/v1/drivers/ver/history?season=2024&limit=2` returns only 2024 profiles and 2 newest 2024 races; default request returns both profiles (4 races); `limit=0` returns 422. | Route ignores query params: returns all profiles and up to 40 races regardless of `season`/`limit`; `limit=0` returns 200. |
| **F4** | Export custom research query results as CSV from the Research Copilot Lab (in addition to the existing JSON export). | `frontend/src/utils/queryCsv.ts` (new), `frontend/src/workspaces/ResearchCopilotLab.tsx` | `frontend/src/utils/queryCsv.benchmark.test.ts`: `queryResultToCsv(result)` produces a header from the union of row keys, escapes commas/quotes/newlines per RFC 4180 (quotes doubled), renders null/undefined as empty, serializes objects/arrays as JSON, and returns `""` for no rows. The test also checks `ResearchCopilotLab.tsx` imports/uses `queryResultToCsv` and renders an “Export CSV” control. | No CSV helper/file exists; importing it fails, and the UI only has `Export Reproducible JSON`. |

### Harder tasks

| ID | Task | Target files | Pass test (written before fix) | Why it fails on baseline |
|---|---|---|---|---|
| **H1** | **Google Sign-In** (full-stack, no real credentials): OAuth login/callback/me/logout backend with signed `HttpOnly` session cookie and CSRF state cookie, plus header Sign in/Sign out control. No new dependencies and no secrets committed. | `backend/apex/config.py`, `backend/apex/api/routers/auth.py` (new), `backend/apex/api/main.py`, `frontend/src/api/client.ts`, `frontend/src/components/AppShell.tsx`, `.env.example` | `backend/tests/test_bench_h1_google_auth.py` (TestClient; monkeypatch `httpx.post`/`httpx.get` as the Google token/userinfo endpoints): login redirects 302 to Google with `client_id`, `redirect_uri`, `response_type=code`, `openid email profile` scope and random `state`; sets `apex_oauth_state` HttpOnly cookie; callback validates state (wrong state → 400), exchanges code, fetches userinfo, sets signed HttpOnly `apex_session` cookie (value not the raw access token), redirects to the frontend; `/auth/me` returns the user with a valid cookie and `{"authenticated": false, "user": null}` for missing/tampered/expired cookies; `POST /auth/logout` clears the cookie; unconfigured login returns 503. The test also checks `AppShell.tsx` has “Sign in with Google”, `/auth/google/login`, `/auth/me` and `/auth/logout` wiring. | Apex has no auth module, config, routes, cookies, or UI; endpoints return 404 and no signed-session logic exists. |
| **H2** | **Live alert acknowledgement workflow**: persist acknowledgement in SQLite, expose authenticated-free acknowledge API, reflect it in live processor snapshots, and add an Acknowledge action in the Live Pit Wall. | `backend/apex/db/sqlite_store.py`, `backend/apex/live/stream_processor.py`, `backend/apex/api/routers/live.py`, `frontend/src/workspaces/LivePitWall.tsx` | `backend/tests/test_bench_h2_alert_ack.py`: create a live processor with a stub provider and emit an alert; snapshot alert shows `acknowledged: false`; `POST /api/v1/live/alerts/{id}/acknowledge` returns 200 with `acknowledged: true` and updated alert; SQLite `list_alerts()`, `GET /api/v1/live/alerts` and `GET /api/v1/live/state?tick=false` all show `acknowledged: true`; repeating is idempotent 200; unknown alert returns 404. Test also checks `LivePitWall.tsx` calls `/acknowledge` and renders an Acknowledge control. | `live_alerts.acknowledged` exists but nothing ever updates it; baseline has no acknowledge method, API route, snapshot field, or UI action. |

### Pass-test and freeze plan (executed)

1. Write the ten pass tests above as new test files; do not modify existing Apex tests.
2. Run each pass test against the untouched `main` baseline and record the failure output (expected: every pass test fails for the reason above).
3. Commit the pass tests to a local Apex branch (no push), record the commit hash and SHA-256 of the task table in this file, and mark Phase 2 **FROZEN**.
4. In Phase 3, each task fix starts from that frozen commit on its own local branch; fixes may create files but may not alter the frozen pass tests. After each fix, run the pass test plus the full backend/frontend test suites and the frontend build.

### Freeze record

- **Apex frozen commit:** `a606c9f2218531121ca6b6ed680369ab5923f055` on local branch `benchmark/phase2-freeze` (parent `59f474d` on `main`). Local only; not pushed. `main` is untouched.
- **Approved task-table SHA-256:** `eb7d84941117db987a24f847dda73525680f3cecb7c789a230c3040d20ae5243` over the 25-line block from `### Bug fixes` up to (not including) the `Pass-test and freeze plan` heading (10 task rows).
- **Pass-test files (added, never edited afterwards):**

| Pass test | SHA-256 |
|---|---|
| `backend/tests/test_bench_b1_query_summary.py` | `0dd0bba41df706aef4d467ff0231f117a83e1905d267424ba8b854f475af2a0e` |
| `backend/tests/test_bench_b2_dataset_validation.py` | `53fe4e660d0d577946a23807aed92789ea113aacf5d91b576a7dc01936a6825f` |
| `backend/tests/test_bench_b4_auth_recursion.py` | `b8975a8d1300e516a5514204931ffd9470c3809b74b02c340af44ed0a6ecbbc2` |
| `backend/tests/test_bench_f1_finding_detail.py` | `e4e2c56eef9db50fade5a1da07648d66c4e360c51b9a774ea6ee145925625e89` |
| `backend/tests/test_bench_f2_workspace_delete.py` | `2eb47df37db23c5b8ddc7d5ca581a6e3556dc0f70a77895f0978d1c8fa39a208` |
| `backend/tests/test_bench_f3_driver_history.py` | `6eaf3c10ed03768e48dbd8d9a52cf4d60ce160452784826d3622cd1f40dc9115` |
| `backend/tests/test_bench_h1_google_auth.py` | `f687e5100a45674d16f3cea85ef22b7dcb50b8f797f31bb345b6879a2cc4f31f` |
| `backend/tests/test_bench_h2_alert_ack.py` | `ee1d1e9ead3d99270782cadf17a70cb03ae14ffa69f3916d0f280b9d66289cca` |
| `frontend/src/api/client.benchmark.test.ts` | `869d38464e70a5779b04da0c097e14ac06ba1ce274affe24fb5dbd66d3cb8ab6` |
| `frontend/src/utils/queryCsv.benchmark.test.ts` | `cd749be71621e8444e939bdbd744c059d558c069235c2c40f00fd1b09187a91d` |

- **Baseline failures (pass tests against untouched `a606c9f`):**
  - B1: `assert 2 == 3` (`overtakes["summary"]["sample_size"]` is the page length 2).
  - B2: `DID NOT RAISE ValueError` for `dataset="bogus"`.
  - B4: `assert 958 == 1` on `_auth_refresh_attempts` (unbounded recursion unwinds).
  - F1: `GET /api/v1/research/findings/BENCH-F1-001` returns 404, expected 200.
  - F2: `DELETE /api/v1/observatory/workspaces/bench-ws-one` returns 404, expected 200.
  - F3: seasonal profiles are `[2023, 2024]`, expected `[2024]` with `season=2024`.
  - H1: settings attrs absent (`Settings has no field ...`); unconfigured login 404 instead of 503; `AppShell.tsx` lacks the Google wiring.
  - H2: alert payload lacks `acknowledged`; `LivePitWall.tsx` lacks `/acknowledge`/`Acknowledge`.
  - B3 (Vitest): fetch called with `http://api.example.test/api/v1//research/findings` (double slash).
  - F4 (Vitest): missing `./queryCsv` module; UI lacks `queryResultToCsv`/`Export CSV`.
- **Existing baseline on the frozen commit:** backend `pytest tests --ignore-glob='tests/test_bench_*'` → `28 passed, 14 warnings` (5.88s); frontend `vitest run src/api/client.test.ts` → `2 passed`; `npm run build` → `1607 modules transformed`, built cleanly (`tsconfig.tsbuildinfo` restored before and after freezing).
- **Freeze rule:** in Phase 3/4 the engine starts every task branch from `a606c9f`, may create files, and must never change any of the ten pass-test files above; the harness re-checks these SHA-256 values after every attempt.

---

## Phase 3 — Engine capabilities (complete)

Status: **complete** (verified locally 2026-12-23; no Phase 4 scoring results yet). The engine is independent of the existing unittest repair runtime so the deliberately broken calculator fixture and its tests stay unchanged.

### Capabilities built

- **Docker verification for Apex gates.** [`scripts/build_apex_test_image.py`](scripts/build_apex_test_image.py) builds local image `lie-apex-test:phase2-frozen` from the pinned `python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14` image and frozen Apex commit `a606c9f` (Node 20 dependencies baked at `/opt/apex/node_modules`). [`docker/apex-test/lie-test`](docker/apex-test/lie-test) runs four fixed gates inside the container: `pass-test` (this task's frozen acceptance test), `backend-existing` (`pytest tests --ignore-glob='tests/test_bench_*'`), `frontend-existing` (`vitest run src/api/client.test.ts`) and `frontend-build` (`npm run build`). [`src/lie/bench.py`](src/lie/bench.py) runs it read-only and network-disabled (`--network=none --read-only --user=65534:65534 --cap-drop=ALL --security-opt=no-new-privileges --cpus=4 --memory=2500m --pids-limit=512`, copies `/workspace-ro` to writable tmpfs `/work`). A baseline is accepted only when `pass-test` exits exactly `1` and the three existing gates exit `0`; a task passes only when all four gates exit `0`.
- **Chunked verified reading and explicit skipped reporting.** [`src/lie/bench_context.py`](src/lie/bench_context.py) reads files in 80-line chunks, hashes every chunk, re-assembles them byte-for-byte and verifies full-file coverage (`coverage=1.0`) and the file SHA-256. Every file in the repository is either `READ` (with lines, bytes, chunks, digest, coverage and shown lines) or `SKIPPED` with a reason (other test file, package init filler, not relevant, outside task source scope, excluded directory, hidden, symlink, unsupported type, binary, oversize, non UTF-8, context budget). Large or budget-limited files are still fully read and verified, and only their most relevant verified chunks are shown in the prompt with explicit `----- excerpt: lines X-Y of Z (markers are not file content) -----` markers.
- **Generic context selection.** Selection combines plain task terms, distinctive test identifiers and quoted literals, condensed failure highlights, route matching (`APIRouter(prefix=...)` + decorators against `/api/v1/...` test URLs) and local Python/TypeScript imports up to depth 3. Optional expansion requires a relevance score of at least 20 and is capped at 3 files.
- **Bounded edit protocol and new files.** The local model returns strict JSON `{"plan": str, "edits": [{"path", "action", "old", "new"}]}` (1–12 atomic edits; actions `replace`, `create`, `append`, `overwrite`). Edits reject test, hidden, dependency, build and data paths; `create` is allowed only under `backend/apex/` or `frontend/src/`. All edits are validated before any write; frozen pass-test hashes are re-checked after applying edits and before committing.
- **Separate branch per task and reported evidence.** Each task uses branch `benchmark/<run_id>/<slug>` and worktree `~/.lie-workspaces/apex-bench/<run_id>/<slug>` starting from `a606c9f`. Passed tasks get a local commit `benchmark(<ID>): <title>`; no push. Failed tasks reset the worktree in `finally`. Each run writes `run.json`, `run-report.md`, per-task `summary.json`, prompt/proposal/patch/verification output files and `events.jsonl`.
- **Retries.** Up to 5 model attempts per task by default, each recording prompt, proposal, changed paths, diff, gates, timings and token usage. Previous attempts are summarized and the latest failure output is included, condensed to key error/assertion lines plus a head/tail raw excerpt when longer than 6,000 characters. Duplicate proposals and rejected edits consume an attempt and are logged.
- **CLI.** `lie bench run --run-id <fresh-id> [--tasks ...] [--model ...] [--num-ctx ...] [--context-chars ...] [--verify-only]` and `lie bench context --root <checkout> --task <ID>` are wired in [`src/lie/bench_cli.py`](src/lie/bench_cli.py) and [`src/lie/cli.py`](src/lie/cli.py).

### Verification output

```text
$ export PATH="$HOME/.local/bin:$PATH" TMPDIR="$HOME/.cache/lie-pytest-tmp"
$ .venv/bin/ruff check .
All checks passed!

$ .venv/bin/pytest -q
242 passed, 1 warning, 90 subtests passed in 28.50s
# 203 existing tests + 39 new tests in tests/test_bench.py; Docker runtime tests included.

$ .venv/bin/lie --state "$HOME/.cache/lie-bench-smoke" bench run --run-id smoke1 --tasks B3 --worktrees "$HOME/.cache/lie-bench-smoke/worktrees"
{"run_id": "smoke1", "task_count": 1, "passed_count": 1, "elapsed_seconds": 36.556,
 "results": [{"id": "B3", "status": "passed", "attempts": 1, "tokens_in": 1572, "tokens_out": 152,
              "commit": "0b61e2ef43dc589609fe2b68b30b54f00c16a88d"}]}

$ .venv/bin/lie --state "$HOME/.cache/lie-bench-smoke" bench run --run-id smoke2 --tasks B1 --worktrees "$HOME/.cache/lie-bench-smoke/worktrees"
{"run_id": "smoke2", "task_count": 1, "passed_count": 1, "elapsed_seconds": 117.826,
 "results": [{"id": "B1", "status": "passed", "attempts": 2, "tokens_in": 10506, "tokens_out": 1156,
              "commit": "40b3dedad379ec380c4c21623cd409a969382e3c"}]}
```

- B3 smoke: all four Docker gates passed on attempt 1 (pass-test 1 test, 28 backend existing passed, 2 frontend existing passed, build transformed 1607 modules); 1 read report with 2 files, 2 verified chunks and explicit skipped counts.
- B1 smoke: attempt 1 fixed `overtakes` only (`pass-test` exit 1; the verification output was fed back into attempt 2 with an excerpted `duck_store.py` read), attempt 2 fixed `incidents` and all gates passed; both attempts recorded in `run-report.md` with diffs and full verification output.
- Baseline Docker verification on all 10 frozen tasks (scratch run `setupcheck4`, not an official Phase 4 run): every task `pass-test` exit 1 with the expected failure, `backend-existing` 0 (28 passed), `frontend-existing` 0 (2 passed), `frontend-build` 0 (1607 modules transformed); 98.4s total (9–11s per task).
- Prompt calibration on the largest selected H2 prompt (49,343 characters) reported `prompt_eval_count: 11815` tokens with `num_ctx=20480`, leaving room for the 4,096-token generation cap; no prompt truncation.
- Pre-flight configuration fix: the first launch of the official `run1` command exited `2` before creating any run directory, worktree, branch or task result: `lie: error: timeout must be a finite number of seconds in (0, 300]` because an engine default model timeout of 360s exceeded the Ollama client's 300s limit. The default was set to 300s, a regression test was added, and Run 1 was started from fresh state. No task had run at that point.
- Deliberately broken calculator fixture and its separate tests are untouched; all 203 existing host tests remained green.

---

## Phase 4 — Scoring log

Scoring formula: a task is **PASS** only if its frozen pass test fails before the fix and passes after the engine's own fix, with all existing Apex tests/build still passing and no pass-test edits. If a human or another AI made the change (or guided it beyond setup), mark it **aided** and it does not count as an unaided pass. Target: **8/10 unaided passes**; next milestone **10/10**.

Fill one row per task per full rerun. Failure analysis and the rerun after fixing the most common failure go below the table.

### Run 1 — official baseline run (complete)

- **Run ID:** `run1`; started `2026-12-23T07:28:04+00:00`, finished `2026-12-23T08:25:14+00:00`.
- **Model:** local `qwen3:8b` only (`num_ctx=20480`, `context_chars=42000`, up to 5 attempts per task). No paid API calls.
- **Result:** **3/10 passed** (`B1`, `B3`, `F2`), 7 failed with attempts exhausted.
- **Elapsed:** 3,430.125 s (57m 10s) wall clock for all 10 tasks.
- **Tokens:** 319,997 input / 25,702 output (345,699 total). Tokens for a timed-out model call are unavailable and recorded as zero for that call.
- **Artifacts:** `~/.lie/benchmark/runs/run1/` (`run.json`, `run-report.md`, per-task `summary.json`, prompts, proposals, patches, verification output). Left untouched.
- **Unaided?** Yes. The engine received only each task's short plain-language goal and used local `qwen3:8b`; no human, GPT, assistant or Antigravity help was given to the engine's answers. Post-run failure diagnosis (engineering only, not solving tasks) was discussed with GPT/Codex.

| Task | Type | Run 1 result | Unaided? | Time | Tokens (in/out) | Model | Help / notes |
|---|---|---|---|---|---|---|---|
| B1 | Bug | **PASS** (2 attempts; commit `29e5ef4a24`) | Yes | 100.45 s | 10,506 / 1,156 | qwen3:8b | Attempt 1 applied an incomplete fix (`pass-test` exit 1); attempt 2 fixed `incidents` as well and all 4 gates passed. |
| B2 | Bug | **FAIL** — attempts exhausted | Yes | 345.53 s | 52,612 / 4,293 | qwen3:8b | Attempts 1–4 rejected edits (`replace` no-op ×1, anchor matched 0 times ×3); attempt 5 applied an edit referencing undefined `root_validator`, breaking collection (`NameError`) in pass-test and existing backend tests. No commit. |
| B3 | Bug (frontend) | **PASS** (1 attempt; commit `1d857cf1b3`) | Yes | 32.80 s | 1,572 / 152 | qwen3:8b | Normalized trailing slash in `frontend/src/api/client.ts`; all 4 gates passed. |
| B4 | Bug | **FAIL** — attempts exhausted | Yes | 154.62 s | 29,596 / 1,211 | qwen3:8b | Attempt 1 applied a bounded-retry change but pass-test still failed; attempts 2/4 rejected anchors (0 matches); attempts 3/5 duplicate proposals. No commit. |
| F1 | Feature | **FAIL** — attempts exhausted | Yes | 283.97 s | 39,461 / 3,317 | qwen3:8b | All 5 attempts rejected before verification: attempts 1–4 `replace` anchors matched 0 times (model tried to edit non-existent route/store blocks); attempt 5 duplicate proposal. No commit. |
| F2 | Feature | **PASS** (1 attempt; commit `202d2ba65c`) | Yes | 81.98 s | 9,417 / 349 | qwen3:8b | Added SQLite delete and DELETE route; all 4 gates passed. |
| F3 | Feature | **FAIL** — attempts exhausted | Yes | 337.93 s | 53,590 / 2,916 | qwen3:8b | Attempt 1 applied an incomplete query-filter change (pass-test exit 1); attempts 2–3 rejected anchors, attempt 4 no-op edit, attempt 5 duplicate proposal. No commit. |
| F4 | Feature (frontend) | **FAIL** — attempts exhausted | Yes | 486.47 s | 32,133 / 4,744 | qwen3:8b | Attempt 1 rejected for targeting the frozen test file; attempt 2 created `queryCsv.ts` with an unterminated string literal, failing pass-test and frontend build; attempt 3 rejected overwrite with non-empty `old`; attempts 4–5 rejected anchors. No commit. |
| H1 | Hard — Google Sign-In | **FAIL** — attempts exhausted | Yes | 1,113.45 s | 34,033 / 4,449 | qwen3:8b | Attempts 1 and 3 timed out at the 300 s model limit; attempt 2 applied an edit importing nonexistent `auth_router` (`ImportError`); attempts 4–5 rejected anchors (model tried to replace code it planned to add). No commit. |
| H2 | Hard — alert acknowledgement | **FAIL** — attempts exhausted | Yes | 492.26 s | 57,077 / 3,115 | qwen3:8b | Attempt 1 applied a partial multi-file change but pass-test failed and `LivePitWall.tsx` had a TypeScript syntax error (`TS1005`); attempt 2 rejected anchor (0 matches); attempt 3 no-op edit; attempts 4–5 duplicate proposals. No commit. |

**Run 1 totals:** 39 attempts: 3 passed, 7 failed verification, 21 rejected edits (16 `replace` anchors matched zero times, 3 no-op `replace`, 1 attempt to edit a frozen test, 1 malformed overwrite), 6 duplicate proposals, 2 model timeouts.

### Failure analysis (Run 1 → next attempt)

1. **Dominant failure — unusable edit anchors (21 of 36 failed attempts).** The local 8B model often copied or invented anchors that did not match the file exactly. In some cases a small indentation difference caused the mismatch (for example B2's `ResearchQueryRequest` field was copied with 8 leading spaces instead of 4); in others the model tried to `replace` a block that did not exist yet instead of using `create`, `append` or a creation edit (F1, H1, H2). The next engine change should make edit application tolerant of whitespace-only anchor differences when the match is unique, and make the prompt/rule explicit that new blocks cannot be `replace`d.
2. **Repeated proposals waste attempts (6 of 36 failed attempts).** After an invalid edit, the model sometimes returned the same edit again and the engine only logged a duplicate; a duplicate currently consumes an attempt. Tightening feedback and/or rejecting repeated proposals without spending a Docker verification is an engine-side improvement.
3. **Model capability limits.** Several failures were genuine model mistakes even after an edit applied: undefined names/imports (B2, H1), incomplete multi-file changes (B4, F3, H2), malformed TypeScript (F4, H2), and two 300 s timeouts on the large H1 prompt. These are not test or benchmark-rule issues.

No benchmark test, pass test, task table or scoring rule was changed after the freeze for Run 1. The only pre-Run-1 engine change was commit `f30e663` (default benchmark model timeout 360 s → 300 s), made before any task ran and recorded in Phase 3.

### Engine hardening after Run 1 (before Run 2)

Targeted an edit-application problem, not the model or the tests:

- **Whitespace-tolerant unique anchors.** If an exact `old` anchor does not match, `src/lie/bench.py` now retries with a whitespace-normalized search only when it identifies a single unique match, then re-indents the replacement to the matched block's indentation (`_whitespace_tolerant_replace`, `_leading_inline_indent`, `_reindent_replacement`). A no-op or non-unique edit is still rejected before any file is written.
- **Clearer edit rules in the prompt.** `replace` must target text already present in the shown file; new code or blocks must use `create`, `append` or `overwrite`; identical edits from an earlier attempt must not be repeated.
- **Tests.** `tests/test_bench.py` grew from 39 to 41 tests covering whitespace-tolerant anchors, re-indentation, non-unique fallback rejection, prompt rules, and the existing gates.
- **Host verification after hardening:** `.venv/bin/ruff check .` → `All checks passed!`; full suite → `303 passed, 1 warning, 90 subtests passed in 51.21s`. No benchmark pass-test or fixture source was edited.

### Run 2 — INCOMPLETE (stopped on user request)

- **Run ID:** `run2`; started `2026-12-23T09:26:07+00:00`; stopped on user request at about `2026-12-23T09:31Z` during B2 attempt 1's Docker verification. **Not finished; not a completed score run.**
- **Engine used:** post-Run-1 hardening above (whitespace-tolerant unique anchors, explicit `create`/`append`/`overwrite` rule, duplicate-edit rejection).
- **Model:** local `qwen3:8b` only (`num_ctx=20480`, `context_chars=42000`, up to 5 attempts per task). No paid API calls.
- **Partial result:** **0/10 passed so far** — only B1 finished (failed); B2 was interrupted during its first attempt; B3, B4, F1, F2, F3, F4, H1 and H2 were never started.
- **Artifacts:** `~/.lie/benchmark/runs/run2/` including B1's full attempt files, B2's partial baseline/prompt/context files, and `run-report.md`. The persisted `run.json` was last written at B1's completion (`finished_at: 2026-12-23T09:30:23+00:00`, `elapsed_seconds: 255.67`, `passed_count: 0`, only B1 listed); that field is stale, not a completion timestamp. Run 1 artifacts under `~/.lie/benchmark/runs/run1/` were not modified.

| Task | Type | Run 2 result | Unaided? | Time | Tokens (in/out) | Model | Help / notes |
|---|---|---|---|---|---|---|---|
| B1 | Bug | **FAIL** — attempts exhausted | Yes | 255.46 s | 25,935 / 2,705 | qwen3:8b | Attempts 1–2 rejected edits: `Edit 1: replace produced no change in backend/apex/research/query_builder.py` (attempt 2 proposed two no-op replaces). Attempts 3–5 rejected before writing files or calling Docker as `duplicate_proposal` (`Repeated edit proposal from attempt 2`). No commit. |
| B2 | Bug | **INCOMPLETE** — interrupted during attempt 1 | Yes | 34.94 s to baseline; stopped mid-attempt | — | qwen3:8b | Baseline gates recorded (`pass-test` exit 1, existing backend/frontend tests and build exit 0); attempt 1 context and prompt were generated, but the model/verification step did not finish. No proposal result or commit. |
| B3 | Bug (frontend) | **NOT RUN** | — | — | — | — | Stopped before starting. |
| B4 | Bug | **NOT RUN** | — | — | — | — | Stopped before starting. |
| F1 | Feature | **NOT RUN** | — | — | — | — | Stopped before starting. |
| F2 | Feature | **NOT RUN** | — | — | — | — | Stopped before starting. |
| F3 | Feature | **NOT RUN** | — | — | — | — | Stopped before starting. |
| F4 | Feature (frontend) | **NOT RUN** | — | — | — | — | Stopped before starting. |
| H1 | Hard — Google Sign-In | **NOT RUN** | — | — | — | — | Stopped before starting. |
| H2 | Hard — alert acknowledgement | **NOT RUN** | — | — | — | — | Stopped before starting. |

**What the partial Run 2 showed:** duplicate-edit rejection worked as intended — attempts 3–5 were rejected immediately without spending Docker verification runs. However, the local model kept returning the same unchanged no-op replace edits, so B1 still consumed all 5 attempts with no fix applied. One task is not enough to draw a benchmark conclusion; **Run 1 remains the only full official run**.

### Freeze integrity check (after Run 1)

- Recomputed SHA-256 of the frozen 25-line task-table block in this file: `eb7d84941117db987a24f847dda73525680f3cecb7c789a230c3040d20ae5243` — unchanged.
- All 10 pass-test files at Apex frozen commit `a606c9f2218531121ca6b6ed680369ab5923f055` match the SHA-256 values recorded in the freeze table above.
- Each passing task commit (`29e5ef4a24`, `1d857cf1b3`, `202d2ba65c`) has the frozen commit as its sole parent and changes **zero** pass-test files.
- Run 1 artifacts under `~/.lie/benchmark/runs/run1/` were not modified after completion.

### Freeze integrity check (after Run 2 interruption)

- Recomputed SHA-256 of the frozen task-table block is still `eb7d84941117db987a24f847dda73525680f3cecb7c789a230c3040d20ae5243`; all 10 pass-test files at `a606c9f2218531121ca6b6ed680369ab5923f055` still match the freeze table.
- Run 2 worktrees (`b1-query-summary`, `b2-dataset-validation`) remain at `a606c9f` with no commits and no pass-test edits; Run 2 produced no benchmark commit.
- Run 1 artifacts under `~/.lie/benchmark/runs/run1/` remain untouched; Run 2 artifacts were left as-is when the run was stopped.

### Run 3 — full rerun on all 10 frozen v1 tasks (complete)

- **Run ID:** `run3`; started `2026-12-23T10:04:49+00:00`, finished `2026-12-23T11:31:13+00:00`.
- **Engine commit at launch:** `1eb5a0c` (post-Run-1 hardening + honest lifecycle/atomic checkpoints; no task-specific tuning).
- **Model:** local `qwen3:8b` only (`num_ctx=20480`, `context_chars=42000`, up to 5 attempts per task). No paid API calls.
- **Result:** **2/10 passed unaided** (`B3`, `B4`), 8 failed with attempts exhausted.
- **Elapsed:** 5,184.705 s (1h 26m 25s) wall clock for all 10 tasks.
- **Tokens:** 316,231 input / 34,825 output (351,056 total; timed-out calls record 0).
- **Artifacts:** `~/.lie/benchmark/runs/run3/` (`run.json`, `run-report.md`, per-task `summary.json`, prompts, proposals, patches, verification output). Left untouched.

| Task | Type | Run 1 | Run 3 | Time (R3) | Tokens in/out (R3) | Failure category (R3) | Notes (R3) |
|---|---|---|---|---|---|---|---|
| B1 | Bug | **PASS** (2 att) | **FAIL** (5 att) | 166.74 s | 25,935 / 2,705 | **Engine bug** + model mistake | Attempts 1–2 rejected (`replace` produced no change in `query_builder.py`); attempts 3–5 `duplicate_proposal` repeating attempt 2 after the duplicate handler overwrote `last_failure`. |
| B2 | Bug | **FAIL** (5 att) | **FAIL** (5 att) | 425.52 s | 55,131 / 2,724 | Model mistake | Attempt 1 no-op replace; attempts 2–4 failed Docker gates (attempt 4 exit `2`); attempt 5 anchor matched 0 times. |
| B3 | Bug (frontend) | **PASS** (1 att) | **PASS** (1 att; commit `7bf338439c`) | 54.36 s | 1,748 / 152 | — | 1-file fix in `frontend/src/api/client.ts`; all 4 gates passed. |
| B4 | Bug | **FAIL** (5 att) | **PASS** (2 att; commit `8282ff3dd3`) | 133.05 s | 12,955 / 749 | — | Attempt 1 `pass-test` exit `1`; attempt 2 fixed `backend/apex/live/providers.py`; all 4 gates passed. |
| F1 | Feature | **FAIL** (5 att) | **FAIL** (5 att) | 372.88 s | 40,341 / 3,910 | Model mistake + engine bug | Attempts 1–4 `replace` anchor matched 0 times in `predictive_research.py`; attempt 5 `duplicate_proposal` repeating attempt 3. |
| F2 | Feature | **PASS** (1 att) | **FAIL** (5 att) | 249.09 s | 35,167 / 1,559 | **Engine bug** + model mistake | Attempt 1 used `append` (added method outside `SQLiteStore`, `AttributeError`); attempt 2 no-op replace; attempts 3–5 `duplicate_proposal` repeating attempt 1 after `last_failure` was overwritten. |
| F3 | Feature | **FAIL** (5 att) | **FAIL** (5 att) | 467.76 s | 52,590 / 4,691 | Model mistake | Attempt 1 no-op replace; attempts 2–5 `replace` anchor matched 0 times in `intelligence_sim.py`. |
| F4 | Feature (frontend) | **FAIL** (5 att) | **FAIL** (5 att) | 758.40 s | 34,777 / 8,281 | Model mistake | Attempts 1/4 mismatched anchors in `ResearchCopilotLab.tsx`; attempt 2 rejected test-file edit (`queryCsv.benchmark.test.ts`); attempts 3/5 created `queryCsv.ts` with unterminated string literal (`frontend-build` exit `1`). |
| H1 | Hard — Google Sign-In | **FAIL** (5 att) | **FAIL** (5 att) | 1,512.52 s | 0 / 0 | Model mistake (hardware/latency limit) | All 5 calls timed out at 300 s on the 45–51 KB prompt with local `qwen3:8b` (`tok=0+0`). |
| H2 | Hard — alert acknowledgement | **FAIL** (5 att) | **FAIL** (5 att) | 1,043.24 s | 57,587 / 10,054 | Model mistake | All 5 attempts rejected: large 2.3–3.0 KB `replace` anchors matched 0 times in `LivePitWall.tsx`. |

**Run 3 totals:** 43 attempts: 2 `passed`, 7 `failed_verification`, 22 `rejected_edits` (16 `replace` anchor matched 0 times, 5 `replace` produced no change, 1 attempt to edit a test file), 7 `duplicate_proposal`, 5 `model_error` (all 300 s timeouts on `H1`).

**Run 3 failure grouping:**
- **Engine bug:** `duplicate_proposal` in `src/lie/bench.py` replaced `last_failure` with a generic duplicate warning instead of preserving the real error/test failure, trapping retries in identical-proposal loops (`B1` ×3, `F2` ×3, `F1` ×1). Fixed in this cycle by prepending the duplicate notice to the existing `last_failure`.
- **Model mistake:** Mismatched/oversized `replace` anchors (16 attempts, especially `F1`, `F3`, `H2`), no-op replaces (5 attempts), wrong `append` placement (`F2`), unterminated TS string literals (`F4`), test-file edit attempt (`F4`), and 5×300 s local inference timeouts on `H1`'s 45–51 KB prompt.
- **Unfair test:** **None.** Every task failed its baseline `pass-test` (exit `1`) and passed all three existing gates (`backend-existing=0`, `frontend-existing=0`, `frontend-build=0`).

**Freeze integrity check (after Run 3):**
- Both passing commits (`7bf338439c8132f48de1960056a26a71f529ebf1`, `8282ff3dd3686be1d6f6409d2917453326325767`) touch exactly 1 source file each (`frontend/src/api/client.ts` and `backend/apex/live/providers.py`) and zero pass-test files.
- Apex `benchmark/phase2-freeze` remains at `a606c9f2218531121ca6b6ed680369ab5923f055`.
- Run 1 and Run 2 artifacts remain untouched.

### Stronger-model comparison proposal (NOT executed — awaiting user OK)

To isolate model capability on the **exact same 10 frozen v1 tasks and same engine code** (changing only `--model`), options for the 16 GB M5 MacBook Air (512 GB disk):

| Option | Model | Download size | Peak RAM (with `num_ctx=20480`) | Cost | Notes |
|---|---|---|---|---|---|
| **Local A (recommended)** | `qwen2.5-coder:7b` (Q4_K_M, Ollama) | ~4.7 GB | ~7–9 GB unified memory | **$0** (local) | Coding-specialized 7B; fits comfortably alongside Colima/Docker (~2–3 GB) on 16 GB RAM; avoids swap/300 s timeouts. |
| **Local B** | `qwen2.5-coder:14b` (Q4_K_M, Ollama) | ~9.0 GB | ~12–14 GB unified memory | **$0** (local) | Much stronger coder, but tight on 16 GB unified memory while Colima + Docker run (likely slower on `H1`/`H2`). |
| **Local C** | `devstral:24b` / `qwen3-coder:30b` | ~14–19 GB | >16 GB | **$0** (local) | Does **not** fit comfortably on 16 GB unified memory — expect heavy swapping/timeouts. Not recommended. |
| **Hosted API (optional)** | Any opted-in coding API model | 0 GB local | 0 GB model RAM | Paid per token (~$0.20–$3 for ~350k in / 35k out tokens depending on model) | Requires explicit key, data-transfer authorization, and budget cap; not run. |

**No model was downloaded and no paid API was called.** Reply with which option you approve before any download or hosted run.

### Unseen-repo evaluation (generic Auto Debug, no tuning)

Evaluated the unchanged engine on two brand-new local repositories under `~/.lie-workspaces/unseen-eval/` (local `qwen3:8b`, existing local Docker image `lie-apex-test:phase2-frozen`, no downloads, no installs, no prompt/code tuning to either repo, spoiler comments removed before running, `--max-bugs 1 --max-minutes 4 --attempts 3`).

| Run ID | Repo | Mode / task | Result | Time | Tokens | Original unchanged? | Notes |
|---|---|---|---|---|---|---|---|
| `unseen-py-1` | `ledger-py` (Python) | Review — find planted `split_total` bug | **FAIL** (`no_bugs_found`) | 3.33 s | 877 | Yes | Missed planted bug in 1 review call. |
| `unseen-py-2` | `ledger-py` (Python) | Goal — add `summarize_by_category` | **FAIL** (`proven_unfixed`) | 50.88 s | 6,769 | Yes | Proof test committed; fix attempts failed (`invalid_edits: old text must not be empty`, then 2 `duplicate_proposal`). |
| `unseen-py-3` | `ledger-py` (Python) | Goal — reject negative `rate_percent` in `apply_tax` | **PASS** (`fixed`) | 23.88 s | 2,618 | Yes | Proof test failed on original, fix passed full suite on attempt 1. |
| `unseen-ts-1` | `booking-ts` (TypeScript) | Review — find planted `overlaps` bug | **FAIL** (`no_bugs_found`) | 2.99 s | 674 | Yes | Missed planted bug in 1 review call. |
| `unseen-ts-2` | `booking-ts` (TypeScript) | Goal — add `bookingsForRoom` | **FAIL** (`proven_unfixed`) | 128.98 s | 7,996 | Yes | Proof test committed; fix attempt 1 failed tests, attempts 2–3 `duplicate_proposal`. |
| `unseen-ts-3` | `booking-ts` (TypeScript) | Goal — throw on `endHour < startHour` in `totalHours` | **FAIL** (`proven_unfixed`) | 100.74 s | 8,540 | Yes | Proof test committed; fix attempt 1 failed tests, attempts 2–3 `duplicate_proposal`. |

**Totals:** **1/6 passed (`fixed`)**, 3/6 `proven_unfixed` (proof verified, fix failed/looped), 2/6 missed in review mode. All 6 generated valid `project-config.json`, kept the original repo digest unchanged, and ran offline inside Docker. Note that `unseen-ts-1..3` passed `--config` pointing to the locally installed Vitest binary in `lie-apex-test:phase2-frozen` with `NODE_PATH` (zero Apex references in engine code). Artifacts remain under `~/.lie-unseen-state/auto-debug/runs/`.
