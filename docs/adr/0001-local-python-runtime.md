# ADR 0001 · Local Python runtime

Status accepted for Milestone 1.

Use Python 3.12 and a synchronous bounded vertical slice before adding asynchronous scheduling. Persist explicit transitions in SQLite and keep snapshots on disk. An external workflow engine would introduce dependencies and substantially more operational state. The runtime and CLI are separate so future orchestration can call the same components.

Use Docker with a fixed unittest command, a read-only snapshot and local-only model access. Host execution cannot offer equivalent isolation. Additional VM-based sandboxes remain candidates for stronger isolation. Use native Ollama structured generation before introducing a multi-provider dependency. A deterministic model exercises the same repair contract without requiring a network service or a model download.
