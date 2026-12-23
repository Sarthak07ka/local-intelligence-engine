# Changelog

## Unreleased

- Add local Python source snapshots, Docker unittest execution, SQLite run history and human-reviewed patch export.
- Add deterministic calculator repair and a local Ollama adapter.
- Establish private development repository, CI and cross-agent handoff.
- Add checkpoint replay, cooperative pause/cancellation, AST and SQLite search, project notes, cited research, and guarded hosted model adapters.
- Add bounded repair graphs, a React workspace backed by a loopback API, and read-only MCP repository search.
- Add independent Git checkout duplication for parallel agent apps.
- Rework Repository Study into a static whole-repository map with content-cached per-module summaries, summary-guided full-file reads, explicit read/skipped reports, live job progress, and draft patches grounded in complete files.
- Resolve the active local Docker unix socket from `DOCKER_HOST`, `/var/run/docker.sock`, or the active Docker context, report it in `lie doctor`, and use it for sandbox execution.
