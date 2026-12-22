# Architecture

The CLI composes a model adapter, repository snapshot, Docker test runner, debugger and SQLite event store. The model proposes bounded file replacements as data. The user chooses the test command and controls acceptance. Workspace IDs are local UUIDs. The original repository is read only during the run. Docker tests run with networking disabled and a read-only repository mount. Later milestones extend these interfaces.

## Model interface

Module `lie.model` exports `Proposal` (Pydantic model with plan: str, hypothesis: str, edits: dict[str, str]), `Model` (protocol with propose(goal: str, files: dict[str, str], failure: str) -> Proposal), `FixtureModel()` and `OllamaModel(model: str)`. Ollama defaults to loopback. The fixture changes calculator.py from subtracting to adding when the supplied source contains the fixture's exact bug.
