# Handoff

Read AGENTS.md, ARCHITECTURE.md and SECURITY.md first. The acceptance baseline is a trusted Python repository with failing unittest cases. Install with README.md and verify with `ruff check .`, `LIE_REQUIRE_DOCKER=1 pytest -q` and `npm --prefix desktop run build`. Browser acceptance requires Chromium and Docker. The Mac used for development has Ollama and Python 3.12 but lacks Docker.

## Next implementation checkpoint

Finish repository intelligence before increasing model autonomy. Extend Tree-sitter scope resolution into references and dependencies and add a multilingual retrieval fixture. Test line provenance, syntax error recovery, file deletion and secret exclusion before increasing the current bounded vector search corpus. Preserve the SQLite-only deployment and compare lexical retrieval against hybrid results on labeled queries.

After that, add an independent verifier role with a typed artifact that separates code review from test evidence. Extend the graph for a real multi-file feature with shared integration verification. Add hosted provider failure matrices, persistent account-level budget controls, search/PDF research workflows and cited experiment artifacts. The current browser runs against FastAPI. Tauri and distribution require a native toolchain, packaging, permissions and tests. A complete security audit and comparative benchmarks remain open.

The browser now opens in Repository Study. The next feature checkpoint is moving study drafts into a sandboxed apply-and-test flow for capable projects. Apex needs an executor that can run its Pytest and frontend checks. Keep imported code read-only until there's an isolated worktree and a trusted, configured test command.
