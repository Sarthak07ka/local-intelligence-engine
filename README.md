# Local Intelligence Engine

A local-first workspace for diagnosing failing Python projects, generating repairs, and reviewing test evidence. The CLI and React workspace share a SQLite journal, isolated Docker runner, and model adapters.

## Install

Requires Python 3.12. The repair runner also needs Docker with a local unix socket. On Linux the default is `/var/run/docker.sock`; on macOS, Docker Desktop or Colima can expose a per-user socket. `lie` resolves the daemon in this order: an explicit `unix://` `DOCKER_HOST`, `/var/run/docker.sock`, then the active Docker context endpoint (for example Colima's `~/.colima/default/docker.sock`). Non-unix and remote endpoints are not used for test execution. Ollama and Node.js 22+ are optional for local model generation and the browser workspace, respectively.

```sh
git clone https://github.com/Sarthak07ka/local-intelligence-engine.git
cd local-intelligence-engine
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[server,mcp,dev]'
docker pull python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
```

Run `lie doctor` to inspect the local prerequisites, print the resolved `docker_host`, and check for the pinned Docker image.

On macOS with Colima, only directories shared with the VM can be bind-mounted. `$HOME` is shared by default; if a test or command puts its state directory under `/private/var/folders`, run it with a `TMPDIR` under `$HOME` (for example `TMPDIR="$HOME/.cache/lie-tmp" .venv/bin/pytest -q`). The CLI's default `~/.lie` state directory works without changes.

## Diagnose a failing fixture

```sh
lie debug fixtures/calculator "Repair addition" --fixture-model
lie history RUN_ID
lie diff RUN_ID
lie approve RUN_ID
```

For a separate local model review, run `lie review RUN_ID --ollama-model YOUR_REVIEW_MODEL`. The review records findings against the verified patch digest and leaves approval to you.

Approval exports the verified diff and prints its path. Review it before applying it to the selected checkout. Source snapshots and run events default to a private `~/.lie` directory. To change this, pass `lie --state PATH` before the subcommand. State must be outside the source repository.

Use `--ollama-model YOUR_INSTALLED_MODEL` to generate a proposal from a real local model. Repeat it to set explicit fallback order. Configure Ollama with `OLLAMA_NO_CLOUD=1` if you require local inference. A self-hosted daemon is treated as a trusted component.

```sh
lie pause RUN_ID
lie resume RUN_ID --fixture-model
lie cancel RUN_ID
lie workflow fixtures fixtures/repair-workflow.json
lie search fixtures/calculator 'add' --limit 5 --persist
lie search fixtures/calculator 'combine two numbers' --embedding-model YOUR_EMBEDDING_MODEL
```

Pause and cancellation take effect at safe boundaries. Resume uses the sealed baseline after interruption or pause. Workflow manifests coordinate separately isolated repairs with explicit dependencies.

## Auto Debug a repository

```sh
lie auto-debug fixtures/autodebug/python_inventory --run-id demo-python
lie auto-debug https://github.com/OWNER/PUBLIC_REPO --run-id demo-github --model qwen3:8b
```

`lie auto-debug` accepts a local folder or a public `https://github.com/owner/repo` URL, detects the language and test framework, reviews verified source chunks, proves candidate bugs with new failing tests, and fixes proven bugs one at a time on separate local branches. All tests run only in Docker; the original folder, existing tests, and unproven guesses are never modified or fixed. Defaults stop at 10 proven bugs, 30 minutes, 300,000 tokens, and 5 proof/fix attempts per bug. It prints a report and writes state, branches, reports, and JSONL evidence under `<state>/auto-debug/runs/<run-id>/`.

The Python adapter completed a live Docker run (`live-python-1`: 2/5 planted bugs found, 1 fixed, 0 scored false alarms, 3 missed; one proof premise was semantically wrong). JavaScript/TypeScript completed a clean pipeline run (`live-typescript-3`: 1/5 found and fixed, 0 false alarms, 4 missed); earlier runs are kept in the record (`live-typescript-1`: 2/5 found, 1 fixed, 1 proven false alarm; `live-typescript-2`: wrong proof arithmetic). Recall is low. Java, Go, Rust, and C/C++ adapters are implemented and unit-tested only; their local Docker images are absent, images are never pulled (`--pull=never`), and dependency installs stay off without `--allow-install`. No images or tools were downloaded for Auto Debug; downloading them requires your approval.

Use `scripts/score_autodebug_run.py <run-id> --fixture python_inventory` to score a run against ground truth without modifying it. Full design, safety rules, live results, and limitations are in [docs/auto-debug.md](docs/auto-debug.md).

## Open the workspace

```sh
npm --prefix desktop ci
npm --prefix desktop run build
lie serve fixtures/calculator --ui desktop/dist
```

Open http://127.0.0.1:8349. Choose the authorized workspace at service startup. The service runs one repair at a time and is intended for a trusted local OS session.

## Duplicate a checkout for separate AI apps

```sh
mkdir -p ../agent-copies
lie duplicate . ../agent-copies/antigravity --agent antigravity --ref main
lie duplicate . ../agent-copies/opencode --agent opencode --ref main
```

Open each printed directory in its corresponding app. Each copy gets its own Git database and `agent/NAME` branch at the requested commit, without a configured remote. The duplicator copies committed history reachable from the base. It reports whether the original has local changes. Add `--include-tracked-changes` to copy staged and unstaged tracked edits when duplicating from the source HEAD. Untracked files are excluded. To review an agent's result, run `git -C COPY_PATH diff BASE_COMMIT` using the reported base.

## Research, memory and MCP

```sh
lie memory demo add project "Confirm negative-input behavior" --provenance "Fixture notes"
lie memory demo list
lie research demo fetch https://docs.python.org/3.12/library/unittest.html
lie research demo evidence SOURCE_ID START_LINE END_LINE
lie research demo claim verified "unittest supports test automation" --evidence EVIDENCE_ID
lie research demo report
lie mcp fixtures/calculator
```

Use `research import` for local UTF-8 sources. On a Python installation with a missing CA bundle, configure `SSL_CERT_FILE` to a trusted system CA bundle before fetching. MCP exposes only repository search over stdio and is normally launched by an MCP client.

For hosted provider setup, see [Model providers](docs/providers.md). See [SECURITY.md](SECURITY.md), [PROGRESS.md](PROGRESS.md), and [HANDOFF.md](HANDOFF.md) for limitations, verification and remaining milestones.

### Study a repository from a goal

Open **Repository Study**, paste a public GitHub repository link or leave the path as `.` to study the current workspace, and enter a plain-language goal. The current local configuration uses the installed Ollama model `qwen3:8b` and never calls a hosted provider.

Study maps the repository into bounded text files and directory-based modules before asking the model anything. Hidden, dependency, generated, binary, private-key, credential and environment paths are excluded from the map, and symbolic links are not followed. Each module is summarized from file paths, symbols, imports and short profiles in its own small local-model call. Summaries are cached in `study_cache.sqlite` under the state directory, keyed by model, module name and module content digest, so reruns and different goals reuse cached summaries until that module changes.

The cached summaries and a summary-based candidate shortlist then guide one local-model selection call choosing up to eight files. Those files are read in full within a 24 KB per-file limit and a 26,000-character aggregate budget before the final analysis call reports what the app does, findings grounded in the read files, concrete verification steps, and an optional draft patch. The UI shows repository metrics, every module summary marked **Cached** or **New**, the files read in full with the reason each was selected, and every skipped file grouped by its skip reason with excluded directories listed separately. Static study never runs tests or applies edits; a draft patch only appears when proposed edits can be matched to the read source and validated together.

The foreground endpoint is `POST /api/v1/study`. The workspace UI uses `POST /api/v1/study/jobs` and polls `GET /api/v1/study/jobs/{id}` for live progress; only one study runs at a time. For private repositories, start the web server with a local checkout as its workspace. A first run on a large repository can take a few minutes with a local 8B model; later runs skip unchanged module summaries.
