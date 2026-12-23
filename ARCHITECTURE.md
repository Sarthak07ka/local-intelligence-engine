# Architecture

The CLI and loopback FastAPI service compose typed adapters around a bounded Python repair runtime. The React workspace calls the same versioned HTTP service and follows durable events over SSE.

| Boundary | Contract |
|---|---|
| Source | Authorized UTF-8 Python snapshot, bounded file and aggregate size, clone-independent run directory |
| Model | `Model.propose(goal, files, failure) -> Proposal`, with a plan, hypothesis and whole-file replacements |
| Sandbox | `TestRunner.test(workspace) -> TestResult`, with observed exit code and bounded output |
| Journal | Append-only SQLite transitions and immutable baseline/attempt directories |
| Verification | Failing baseline, passing candidate test identities, approved export of the recorded digest |
| Control | File lock for one worker per run, durable cooperative pause/cancel requests, bounded resume |
| Context | Python AST and Tree-sitter spans with SQLite FTS5 with lexical ranking and source line provenance |
| Workflow | User-authored acyclic task graph, bounded workers, individual repair artifacts and dependency outcomes |
| Knowledge | Explicit project partitioning for memory notes, source excerpts and claims |
| Extensions | Read-only repository search exposed through stdio MCP |
| Repository study | Authorized local checkout or public GitHub URL mapped into bounded text files and modules; cached per-module local summaries; summary-guided file selection and full-file reads; grounded findings, verification steps, optional draft patch and explicit read/skipped report. Static only; tests are never run. |
| Benchmark engine | Independent of the unittest runtime: per-task Git branch/worktree from a frozen Apex commit; chunked verified reads with explicit read/skipped reports; bounded JSON edits (`replace`/`create`/`append`/`overwrite`); four Docker gates (pass test, existing backend/frontend tests, frontend build); up to 5 recorded attempts; local commits on pass and reset on failure. |
| Auto Debug | Folder or public GitHub input; bounded copy and inventory with verified source chunks; per-language adapters; local-Ollama review, new proof test required before any fix; duplicate fix-edit rejection; one local branch per proven candidate; Docker-only test runs with read-only source mount, unprivileged user, dropped capabilities, no network unless install is explicitly approved, never pulling images; full-suite regression rollback; stop limits; Markdown/JSON/JSONL report and ground-truth scorer. |
| Collaboration | Independent Git copies from pinned commits, separate agent branches and object stores |

Docker has one fixed unittest command and mounts only source snapshots, read-only. Runtime edits cannot target unselected files and common test paths. A candidate may reach `awaiting_approval` only with qualifying sandbox evidence. Approval records export of a digest-matched patch. It does not change the source checkout.

A hosted model requires explicit credential and data-transfer configuration. Hosting, scheduling, indexing and native packaging have independent interfaces. No background daemon is needed for CLI usage.
