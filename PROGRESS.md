# Progress

The private repository has a shared handoff, Conventional Commit history, feature branches, 11 milestone issues, and Linux GitHub Actions.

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
