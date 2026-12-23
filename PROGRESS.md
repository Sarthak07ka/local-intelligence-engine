# Progress

The public repository has a shared handoff, Conventional Commit history, feature branches, 11 milestone issues, and Linux GitHub Actions.

| Area | Verified evidence |
|---|---|
| Python repair | Both calculator tests fail at baseline and pass after the deterministic Docker repair. The original source remains unchanged. |
| Local inference | Installed `qwen3:8b` generated a correct structured calculator proposal in 17.14 seconds on the Mac. The local provider and Linux Docker verification were separate runs. |
| CLI and browser | Linux fixture and Playwright ran a Docker repair, inspection, approval, and export. Narrow-screen browser test covered memory and research navigation. |
| Recovery and sandbox | Linux CI reopens interrupted fixture state, replays the baseline, and verifies a repair. Docker checks UID, mount, network interface and host credentials isolation. |
| Workflow | Two isolated fixture jobs completed in dependency order. No conclusion about model collaboration follows from this example. |
| Retrieval | Python AST and JavaScript/TypeScript Tree-sitter spans, with incremental SQLite FTS5 and content-digest provenance. Context window bounded in the repair loop. |
| Research | Retrieved official Python 3.12 unittest documentation live. Generated one cited claim from the stored text excerpt. |
| Memory and MCP | Scoped local CRUD and export tests. A real stdio MCP client discovers and calls repository search. |
| Provider fallback | Mocked local provider error falls back to a second explicitly listed local model. Hosted provider request formats and estimated-budget guards tested without paid calls. |
| Duplicator | Two real Git checkouts were created at the same commit, and transfer/isolation tests passed. |

Reproduction and measurement details are in [docs/benchmarks/README.md](docs/benchmarks/README.md). Remaining requirements are tracked in [HANDOFF.md](HANDOFF.md) and GitHub Issues.

The integrated implementation at `11883d4` passed 181 Python tests, 90 subtests and two Playwright tests in the [Linux CI run](https://github.com/Sarthak07ka/local-intelligence-engine/actions/runs/51242918039). In addition to injected interruptions, recovery now passes a separate process-termination test that kills the CLI and resumes the same Docker-backed run from SQLite. The browser suite exercises repair, diff review, approved export, code search, memory and research report viewing.

The Python 3.12 Apple Silicon build on the development host does not expose SQLite extension loading. Hybrid search therefore uses bounded exact cosine calculations over SQLite-cached vectors. The installed `all-minilm` model retrieved the calculator addition source from the natural-language query “combine two numbers.” Advisory model review now records a structured verdict against the patch digest and leaves approval to the user.

Repository Study now maps a whole repository, summarizes each module with small goal-independent local Ollama calls, caches those summaries by model/module/content digest in `study_cache.sqlite`, selects files from the summaries, reads them in full within per-file and aggregate budgets, and returns a structured report that lists every module, every file read with its reason, and every skipped file with its reason. On the live Apex workspace (`/Users/sarthakkanodia/.lie-workspaces/apex-intelligence`) with `qwen3:8b`, the first run saw 172 files, mapped 138 files into 20 modules (34 skipped while mapping), read 6 files in full, and reported 166 skipped files in total. It used 22 local model calls, 23,321 input and 3,808 output tokens, and took 213 seconds (job elapsed 218 seconds), caching all 20 summaries. A second run through the live browser UI at `http://127.0.0.1:8349/` reused all 20 cached summaries, made 2 model calls, and completed in 42.4 seconds; the UI showed 20 **Cached** badges, the 6 full-read files with reasons, 13 grouped skipped-file reasons plus `.git`, and the static-study notice. That run proposed `fastapi-users`/`authlib` for Google Sign-In, identified the absent auth routes, session handling and Google credentials, and produced no draft patch because the selected files did not contain a complete editable change; tests were not run. Local verification: 191 Python tests passed with 4 skipped and 90 subtests, `ruff` clean, desktop build passed, and the Playwright study/mocked-job test plus narrow memory/research test passed (2 of 3; the Docker repair test requires Docker, which is absent on the Mac host).
