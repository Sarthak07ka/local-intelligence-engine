# Local Intelligence Engine

A local-first workspace for diagnosing failing Python projects, generating repairs, and reviewing test evidence. The CLI and React workspace share a SQLite journal, isolated Docker runner, and model adapters.

## Install

Requires Python 3.12. The repair runner also needs Docker at `/var/run/docker.sock`. Docker Desktop can create this socket on macOS. Ollama and Node.js 22+ are optional for local model generation and the browser workspace, respectively.

```sh
git clone https://github.com/Sarthak07ka/local-intelligence-engine.git
cd local-intelligence-engine
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[server,mcp,dev]'
docker pull python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
```

Run `lie doctor` to inspect the local prerequisites and check for the pinned Docker image.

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

Open **Repository Study**, paste a public GitHub repository link or leave the path as `.` to study the current workspace, and enter a goal. The current local configuration uses the installed Ollama model `qwen3:8b`. One bounded request summarizes the application, identifies source-backed observations, and proposes a solution. A draft appears when its edits can be matched to the excerpts and validated together. Static study does not execute tests or apply edits. For private repositories, start the web server with a local checkout as its workspace.
