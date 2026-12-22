# Tasks

| ID | Owner | Dependencies | Status | Acceptance | Files | Evidence |
|---|---|---|---|---|---|---|
| M0-R | Antigravity | None | Assigned | Linked evidence and alternatives | docs/research/ | Pending |
| M1-M | OpenCode | Shared contracts | Assigned | Local Ollama and deterministic fixture adapter tests | src/lie/model.py, tests/test_model.py | Pending |
| M1-C | Codex | M1-M | Active | Persisted isolated repair and real test evidence | Other runtime files | Pending |
| M2-R | Codex | M1-C | In verification | Resume after interrupt, enforce retry limit, record cancellation | Runtime, CLI, journal, Docker CI | Host recovery tests passed, Docker CI pending |
| M3-L | Antigravity / Codex | M1-C | Active | Bounded AST and FTS5 retrieval with provenance | src/lie/retrieval.py, tests/test_retrieval.py, CLI | 19 focused tests passed |
| M3-M | Antigravity | None | Active | Scoped local SQLite memory with editing and expiry | src/lie/memory.py, tests/test_memory.py | Pending |
