# Handoff

Read AGENTS.md first. Run `.venv/bin/pytest -q` and `.venv/bin/ruff check .`. The required Docker integration runs in GitHub Actions. Use README.md to reproduce manually.

Next task after a green Docker run is Milestone 2 recovery. Repair attempts are immutable directories and SQLite transitions persist, but there is no resume protocol. Add explicit lease ownership, a recovery transition and deterministic before/after-crash tests. Keep the original repository untouched, and audit orphaned-container cleanup before calling recovery reliable.
