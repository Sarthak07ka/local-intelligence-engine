# Local Intelligence Engine

Local Intelligence Engine is a CLI for repairing small, trusted Python projects with local models. It snapshots Python source, runs the failing unit tests in Docker, asks a model for a bounded repair, and verifies the candidate before offering a patch for review.

## Install

Requires Python 3.12 and a running local Docker daemon at `/var/run/docker.sock`. On macOS, Docker Desktop can create this socket through its settings. Ollama is optional for the deterministic demonstration.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
docker pull python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
```

## Run the fixture

```sh
lie debug fixtures/calculator "Repair addition" --fixture-model
lie history RUN_ID
lie diff RUN_ID
lie approve RUN_ID
```

To use a real local model, start Ollama and replace `--fixture-model` with `--ollama-model YOUR_INSTALLED_MODEL`. The adapter connects to loopback and uses structured JSON. `lie run` and `lie debug` currently invoke the same bounded repair workflow.

Approval exports the verified diff and returns its path. Inspect the patch before applying it to the original checkout with Git. Source snapshots and the run journal live under `~/.lie` by default. Use `lie --state PATH` to choose a private state directory outside the source repository.

```sh
ruff check .
LIE_REQUIRE_DOCKER=1 pytest -q
```

See [SECURITY.md](SECURITY.md) for trust and isolation limits, [ROADMAP.md](ROADMAP.md) for remaining milestones, and [HANDOFF.md](HANDOFF.md) for development state.
