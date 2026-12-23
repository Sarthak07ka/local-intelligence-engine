# Auto Debug

Auto Debug takes a local repository folder or a public GitHub URL, detects the language and test framework, reviews verified source chunks, proves candidate bugs with new failing tests, fixes proven bugs one at a time on separate local branches, and runs every test command inside Docker. The original repository and existing tests are never modified.

Auto Debug is a separate engine from the bounded unittest repair runtime and from the frozen Apex benchmark engine. It is exposed as `lie auto-debug`.

## Command

```sh
PATH="$HOME/.local/bin:$PATH" TMPDIR="$HOME/.cache/lie-pytest-tmp" \
  .venv/bin/lie auto-debug fixtures/autodebug/python_inventory \
  --run-id demo-python --model qwen3:8b
```

A public GitHub repository may be given instead of a folder:

```sh
lie auto-debug https://github.com/OWNER/PUBLIC_REPO --run-id demo-github --model qwen3:8b
```

Only a local folder or a public `https://github.com/owner/repo` URL is accepted. Other URLs and private repositories are rejected; for a private repository, pass a local checkout.

### Defaults and limits

| Option | Default | Meaning |
|---|---|---|
| `--model` | `qwen3:8b` | Local Ollama model; no hosted provider |
| `--language` | `auto` | `auto`, `python`, `typescript`/`javascript`, `java`, `go`, `rust`, `cpp`/`c++` |
| `--max-bugs` | 10 | Stop after this many proven bugs (1–20) |
| `--max-minutes` | 30 | Wall-clock limit in minutes |
| `--max-tokens` | 300000 | Combined prompt + completion token limit |
| `--attempts` | 5 | Maximum proof attempts and fix attempts per candidate (1–5) |
| `--chunk-lines` | 80 | Lines per verified review chunk |
| `--num-ctx` | 20480 | Ollama context window |
| `--model-timeout` | 300 | Seconds per model call |
| `--test-timeout` | 120 | Seconds per Docker test command |
| `--image` | adapter-specific | Local Docker image override (never pulled) |
| `--allow-install` | off | Permit adapter dependency install commands; the container then gets a network during install |

## How it works

1. **Source preparation.** A private copy is made under the state directory. For a local folder, the original tree digest (paths, modes, sizes and file contents, without following symlinks) is recorded before and after the run and reported as `original_unchanged`. A GitHub URL is cloned with depth 1, no submodules, no hooks, no global/system Git config, prompts disabled and redirects disabled; only the copied files are used afterwards.
2. **Copy filters.** Hidden files/directories, dependencies, VCS and build/cache directories, symlinks, binaries, oversized files (10 MB per file) and secret-looking filenames are skipped and listed in the report. This is path/binary filtering, not content-based secret scanning.
3. **Adapter detection.** Each language adapter detects project files and chooses test commands. The default images are Python/TypeScript `lie-apex-test:phase2-frozen`, Java `maven:3.9-eclipse-temurin-21`, Go `golang:1.23`, Rust `rust:1.83-slim`, and C/C++ `gcc:14`.
4. **Verified review.** Readable source is chunked with line numbers, file sizes and SHA-256 hashes. Review units combine modules and bounded verified blocks. The local model returns `ReviewResult` JSON candidates with file, line, title, description and confidence. The review prompt requires concrete contract violations (docstrings, comments, type constraints, validation messages, examples, existing tests) and forbids speculation about invalid or out-of-domain inputs.
5. **Baseline tests.** The adapter's full suite runs once in Docker against the private copy before any edits. Failures are recorded, not silently treated as bugs introduced by Auto Debug.
6. **Proof before fix.** For each candidate, the model writes one new test file using `ProofProposal` JSON. The proof test must fail on the original code with an assertion failure caused only by the new proof test, while baseline outcomes are unchanged. Proof prompts require valid documented inputs and expected values achievable by a correct fix. If the candidate cannot be proven within the attempt limit, or if the proof attempt is invalid, it is recorded as an unproven guess (false alarm) and is **never fixed**. A valid proof test is committed to that candidate's branch.
7. **Fix one bug at a time.** For a proven candidate, the model returns `FixProposal` JSON containing `replace` edits only. Edits are validated (non-test, existing readable source file under the allowed paths, unique match, actual change, size limits) and applied to the private copy. Identical edit sets repeated for the same candidate are rejected as `duplicate_edits` before writing files or calling Docker. The full suite, including all baseline tests and proof tests, runs in Docker. A passing suite commits the fix; a failing suite resets to the proof commit and feeds the failure back, up to the attempt limit. Regressions cannot land on `main`.
8. **Branches and local Git.** Each candidate uses `autodebug/<run-id>/bug-NN-<slug>`. The private copy's `main` starts at the baseline commit. Valid proof tests and passing fixes are committed locally and fast-forwarded into `main`; failed branches stay local with the proof commit and without the failed fix. Nothing is pushed or merged anywhere else.
9. **Stop conditions and report.** The run stops at `all_candidates_processed`, `no_bugs_found`, `max_bugs_reached`, `max_seconds`, or `max_tokens`, and marks remaining candidates `not_checked`. It prints and writes a Markdown report plus JSON/JSONL artifacts.

## State, branches and artifacts

State defaults to `~/.lie/auto-debug/` (override with `lie --state PATH`). A run writes:

```text
<state>/auto-debug/runs/<run-id>/
  repo/            private Git copy; local branches autodebug/<run-id>/bug-NN-<slug>
  run.json         full structured run record, candidates, attempts, tokens, summary
  report.md        human-readable report printed by the CLI
  events.jsonl     append-only run/candidate/attempt events
  calls.jsonl      one record per local model call (phase, seed, tokens, excerpt)
  review.jsonl     one record per verified review unit and response
```

The classifier uses `summary` counts `fixed`, `proven_unfixed`, `guess`, and `not_checked`.

## Docker-only test execution

All test execution goes through `src/lie/autodebug/sandbox.py`:

- `docker run --rm --pull=never` with no image downloads; a missing local image raises `SandboxUnavailable` and the run reports couldn't-check rather than pulling.
- The private copy is bind-mounted read-only, copied into a writable tmpfs, and executed as UID/GID `65534:65534` with `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, memory/CPU/PID and file-size limits, and a host-side timeout.
- `--network=none` unless `--allow-install` is on and the adapter has install commands; only then is the network set to bridge for the install + test script.
- Model output never supplies shell command arguments. Commands come only from the adapter for the detected project.
- Docker daemon resolution reuses `lie.sandbox.docker_host()`: explicit unix `DOCKER_HOST`, `/var/run/docker.sock`, or the active local unix context. TCP/remote endpoints are not used.

## Language support matrix

Adapters exist for all six languages, but "implemented and unit-tested" is not the same as "live-verified". A language is called live-verified only after a Docker run against a planted-bug fixture completes with valid proofs/fixes and no proven false alarm. Recall on the small local model is reported separately and is not grounds to hide earlier failed runs.

| Language | Adapter and default local image | Live verification | Status |
|---|---|---|---|
| Python | pytest; `lie-apex-test:phase2-frozen` | `live-python-1`: 2/5 planted bugs found by proven location, 1 fixed, 1 proven-unfixed, 0 scored false alarms; 3 missed. The proven-unfixed candidate's proof premise was semantically wrong (stock `'5'` at threshold 3) even though its location matched ground truth. | **Live-verified (with caveat)** |
| JavaScript/TypeScript | package test script or `tsc` + `node --test`; `lie-apex-test:phase2-frozen` | `live-typescript-1`: 2/5 found, 1 fixed, **1 proven false alarm** (fractional-stock speculation). `live-typescript-2`: 1/5 proven, 0 fixed, 0 false alarms; proof arithmetic was wrong (expected 21 instead of 20), exposing a bad-proof failure mode. `live-typescript-3`: 1/5 found and fixed, 0 false alarms, 4 missed. | **Live-verified on run 3 (low recall; earlier failures disclosed)** |
| Java | Maven Surefire; `maven:3.9-eclipse-temurin-21` | Adapter unit tests with a scripted sandbox only. Required local image is absent. | Implemented; **not live-verified** |
| Go | `go test ./...`; `golang:1.23` | Adapter unit tests with a scripted sandbox only. Required local image is absent. | Implemented; **not live-verified** |
| Rust | `cargo test --offline`; `rust:1.83-slim` | Adapter unit tests with a scripted sandbox only. Required local image is absent. | Implemented; **not live-verified** |
| C/C++ | Makefile test target or compiled `tests/*` with gcc; `gcc:14` | Adapter unit tests with a scripted sandbox only. Required local image is absent. | Implemented; **not live-verified** |

Other languages are not supported for automated review/proof/fix. They can only be studied or suggested manually by other tools; no claim of testing or support is made.

No Docker images or tools were downloaded or installed for Auto Debug. The Python/TypeScript live runs used the already-present local `lie-apex-test:phase2-frozen` image. Live verification for Java, Go, Rust and C/C++ requires local images/toolchains and explicit user approval before any download; `--allow-install` stays off by default.

## Fixtures and scoring

Two small planted-bug fixtures and ground truth live under `fixtures/autodebug/`:

- `python_inventory`: 5 planted bugs (`pricing-discount`, `cart-quantity`, `stock-restock`, `shipping-boundary`, `catalog-low-stock`).
- `typescript_shop`: 5 planted bugs (`pricing-discount`, `cart-quantity`, `stock-restock`, `shipping-boundary`, `catalog-low-stock`).

Score a completed run without modifying it:

```sh
TMPDIR="$HOME/.cache/lie-pytest-tmp" .venv/bin/python scripts/score_autodebug_run.py \
  live-python-1 --fixture python_inventory
```

The scorer matches candidates to ground truth by file and line tolerance, counts fixed vs proven-unfixed findings, misses, unproven guesses and **proven false alarms** (proven candidates that match no planted bug). A candidate with a valid location but semantically wrong proof still counts as found by location in the scorer; the reports and this document keep that distinction explicit.

## Live verification log

Runs were made on the development Mac with local Ollama `qwen3:8b` and the local `lie-apex-test:phase2-frozen` image; no paid API, no downloads, and the source fixtures remained unchanged.

### Python — `live-python-1` (completed)

- **Result:** `all_candidates_processed`; 113.4 s; 27,677 prompt + 1,300 completion tokens (28,977 total); 12 model calls; 2 candidates proven, 0 guesses, 0 not checked; original unchanged.
- **Bug 01 — cart quantity** (`inventory/cart.py:18`): proof test failed as expected, fix passed full suite, fixed on `autodebug/live-python-1/bug-01-incorrect-total-calculation`. Matches `cart-quantity`.
- **Bug 02 — catalog low stock** (`inventory/catalog.py:85`): proven by a failing test but all 5 fix attempts failed; recorded `proven_unfixed` (`fix_attempts_exhausted`). Location matches `catalog-low-stock`, but the proof expected stock `'5'` at threshold 3 to be low, which is semantically wrong. Scored as found by location, not fixed.
- **Missed planted bugs:** `pricing-discount`, `stock-restock`, `shipping-boundary`.
- **Score:** found 2/5 proven (1 fixed, 1 proven-unfixed), 0 scored false alarms, 3 missed.

### JavaScript/TypeScript — `live-typescript-1` (completed, not clean)

- **Result:** `all_candidates_processed`; 331.1 s (5m 31s); 58,720 prompt + 2,673 completion tokens (61,393 total); 20 model calls; 3 proven candidates, 0 guesses, 0 not checked; baseline 10 tests passed; original unchanged.
- **Bug 01 — cart total** (`src/cart.ts:20`): proof test failed as expected, fix multiplied price by quantity and passed the suite; fixed (proof commit `246864c2`, fix commit `f6f170ce`). Matches `cart-quantity`.
- **Bug 02 — low stock threshold** (`src/catalog.ts:84`): proven and ended `proven_unfixed`. The proof mixed a fractional-stock check (stock 3.999 at threshold 4) with a valid strict-`<` boundary assertion (stock 4 at threshold 4 should not be low stock). Each of the 5 fix attempts removed `Math.trunc` but kept `<=`, so the boundary assertion still failed. Location matches `catalog-low-stock`.
- **Bug 03 — `totalStock`** (`src/catalog.ts:53`): **proven false alarm**. The proof asserted `totalStock([5.9, 3.1]) == 9`, but fixture docs specify stock is a non-negative integer, and both `Math.trunc` and `Math.floor` sum truncated integer parts to 8. It was outside the documented domain. All 5 fix attempts failed; recorded `proven_unfixed`.
- **Missed planted bugs:** `pricing-discount`, `stock-restock`, `shipping-boundary`.
- **Score:** found 2/5 (1 fixed, 1 proven-unfixed), **1 proven false alarm**, 0 guesses, 3 missed.

### Engine hardening after `live-typescript-1`

Before rerunning TypeScript, Auto Debug was tightened to reduce speculation and wasted attempts:

- Review prompt now requires concrete contract violations from shown docs/comments/validation/examples/tests, inspects every function, forbids reporting invalid/fractional/out-of-domain input handling, and tells the model to omit weak candidates because false alarms are costly.
- Proof prompt now requires inputs allowed by the documented/evident contract, correct expected values achievable by a correct fix, and prefers the clearest documented contract violation over speculative edge cases. After `live-typescript-2` exposed wrong assertion arithmetic, it also requires computing and double-checking every expected value.
- Fix prompt instructs the model not to repeat edits identical to an earlier attempt for the same bug.
- The engine fingerprints the concrete edit set (path, action, old, new; plan text ignored) per candidate and rejects exact duplicates as `duplicate_edits` before writing files or calling Docker, feeding the rejection back to the model.
- Regression tests cover the new prompt text and duplicate-edit rejection without an extra sandbox call.
- The report wording was corrected so an unfixed proven bug no longer says its proof "then passed after the fix"; it now says no attempted fix passed verification.

### JavaScript/TypeScript — `live-typescript-2` (completed, bad proof arithmetic)

- **Result:** `all_candidates_processed`; 73.4 s (1m 13s); 21,517 prompt + 645 completion tokens (22,162 total); 9 model calls; 0 fixed, 1 proven-unfixed, 0 guesses, 0 not checked; baseline 10 tests passed; original unchanged.
- **Bug 01 — cart total** (`src/cart.ts:20`): valid location and the reviewer described the bug correctly, but the proof asserted `cartTotal([{price:5.5, quantity:2}, {price:3.0, quantity:3}]) == 21.0`; the correct value is `5.5*2 + 3*3 = 20.0`. The proof failed on the original code as required, so it passed the proof gate, but the correct fix (`total += item.price * item.quantity;`) produced 20.0 and failed. Fix attempt 1 was verified and failed; attempts 2–5 repeated identical edits and were rejected as `duplicate_edits` without extra Docker runs. Ended `proven_unfixed`.
- **Score:** found 1/5 by location, 0 fixed, 0 proven false alarms, 4 missed. This is not a clean run: a wrong proof expectation made the bug unfixable.

### JavaScript/TypeScript — `live-typescript-3` (completed, clean pipeline)

- **Result:** `all_candidates_processed`; 46.8 s; 10,152 prompt + 378 completion tokens (10,530 total); 5 model calls; 1 fixed, 0 proven-unfixed, 0 guesses, 0 not checked; baseline 10 tests passed; original unchanged.
- **Bug 01 — cart total** (`src/cart.ts:20`): proof test computed `expected = 10.5*2 + 5.0*3 + 7.25*4` (65.0) from the documented price×quantity contract, failed on the original code with an assertion failure, and passed after the one-line fix; proof commit `97d546e5`, fix commit `9d5d113c`. Matches `cart-quantity`; fixed.
- **Missed planted bugs:** `pricing-discount`, `stock-restock`, `shipping-boundary`, `catalog-low-stock`.
- **Score:** found 1/5 (1 fixed, 0 unfixed), 0 proven false alarms, 0 guesses, 4 missed. This is the first clean TypeScript pipeline run: no false alarms, valid proof, full suite passed after fix — but recall is low, and the two earlier TypeScript runs remain part of the record.

## Local verification

Commands were run from the repository root with `TMPDIR="$HOME/.cache/lie-pytest-tmp"`:

```text
$ .venv/bin/ruff check .
All checks passed!

$ .venv/bin/pytest -q
303 passed, 1 warning, 90 subtests passed in 51.21s

$ .venv/bin/python scripts/score_autodebug_run.py live-typescript-3 --fixture typescript_shop
Auto Debug score: live-typescript-3 (typescript_shop)
  Model/adapter: qwen3:8b / typescript
  Run: status=completed stop=all_candidates_processed elapsed=46.8s tokens=10530 calls=5
  Original fixture unchanged: True
  Planted bugs found (proven): 1/5 (fixed 1, proven-unfixed 0)
  Found IDs: cart-quantity
  Guesses (unproven, not fixed): 0 (matching truth 0, false alarms 0)
  Proven false alarms: 0
```

The full suite includes the Auto Debug engine tests, Docker scripted smoke tests on both fixtures, and all existing repair/runtime/benchmark tests. No fixture or benchmark pass-test source was modified.

## Known limitations

- **Small local model.** `qwen3:8b` misses most planted bugs (TS runs found 2, 1 and 1 of 5; Python found 2 of 5) and sometimes writes proofs whose premise or arithmetic is wrong (`live-typescript-2`).
- **Earlier TypeScript runs were not clean.** `live-typescript-1` produced a proven false alarm from fractional-stock speculation, and `live-typescript-2` failed because of wrong proof arithmetic; `live-typescript-3` was clean but found only 1 of 5.
- **Ground-truth scoring is location-based.** A semantically wrong proof at a planted location still scores as found; read the report, not just the count.
- **Adapters beyond Python/TypeScript are unproven live.** Java, Go, Rust and C/C++ have adapter code and scripted tests, not real Docker proof runs or local images.
- **Installation is opt-in.** Without `--allow-install`, the sandbox has no network and missing project dependencies fail into couldn't-check. With it, the container temporarily gets network access; review the adapter's install commands first.
- **Secrets filtering is path/binary-based.** Repositories with inline sensitive content should not be given to Auto Debug; copied source is sent only to the configured local Ollama model.
- **No push or merge.** All branches/commits are local to the private copy under the state directory.
