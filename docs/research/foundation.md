# Foundation Research: Local-First Engineering Agent Design

> **Scope & Posture:** Defensive engineering research for ordinary, user-directed software repair in a local-first workspace (Python 3.12, SQLite, Docker, Ollama, CLI-first, no paid API calls). No exploit development, vulnerability reproduction, or offensive workflows are covered.

## Alignment with Project Constraints

From [PROJECT_CONTEXT.md](../../PROJECT_CONTEXT.md), [ARCHITECTURE.md](../../ARCHITECTURE.md), and [PROGRESS.md](../../PROGRESS.md), every architectural choice in this document is evaluated against:

- **Local-first & zero paid calls:** Local UUID workspace IDs, SQLite event store, Ollama bound to loopback by default, deterministic `FixtureModel` for offline verification.
- **Explicit user control:** User-directed repository, user-chosen test command, human-controlled acceptance.
- **Bounded structured edits:** `lie.model` exposes `Proposal` (Pydantic model: `plan: str`, `hypothesis: str`, `edits: dict[str, str]`), `Model` (`typing.Protocol` with `propose(goal: str, files: dict[str, str], failure: str) -> Proposal`), `FixtureModel()`, and `OllamaModel(model: str)`.
- **Read-only baseline & isolated testing:** Original repository stays read-only during runs; Docker tests execute with networking disabled and a read-only repository mount.
- **Defensive-only scope:** Ordinary software repair; no autonomous offensive capability.

---

## 1. Local-First Design & Defensive Threat Boundaries

### Local-First Principles

The [Ink & Switch local-first software essay](https://www.inkandswitch.com/local-first/) frames seven ideals—fast local reads/writes, offline operation, multi-device availability, collaboration, optional network, long-term preservation, and user privacy/ownership. For this single-user engineering CLI, the directly applicable ideals are:

1. **Offline-first execution:** Core loops, state persistence, fixtures, and local inference operate with no internet dependency.
2. **Local data ownership & open formats:** Workspaces use local UUIDs and standard SQLite database files instead of proprietary remote state.
3. **Predictable durability:** Runs remain inspectable and resumable after process exits without cloud coordinators.

### LLM & Agent Risk Baseline

Two official governance references frame defensive boundaries for repository-reading repair agents:

- **OWASP Top 10 for Large Language Model Applications** ([genai.owasp.org](https://genai.owasp.org/llm-top-10/)). Note the identifier shift between the foundational 2023–2025 baseline and the 2026 release:
  - *Prompt Injection* (`LLM01:2025` / `LLM01:2026`): Repository files, comments, commit messages, and test logs are **untrusted data**, never instructions that alter tool policy, test commands, or file boundaries.
  - *Improper Output Handling* (`LLM05:2025`): Model output must pass strict schema validation (`Proposal.model_validate_json(...)`) and path safety checks before touching a snapshot.
  - *Excessive Agency* (`LLM06:2025`): The model proposes bounded file replacements as data (`dict[str, str]`); it does **not** hold arbitrary shell execution, network egress, or write access to the original repository.
  - *Data and Model Poisoning* (`LLM05:2026`): Pin local model tags/digests and treat retrieved index chunks or embeddings as untrusted context.
  - *Unbounded Consumption* (`LLM06:2026`): Enforce hard step, retry, token/context, memory, CPU, PID, and wall-clock budgets.
- **NIST AI Risk Management Framework (AI RMF 1.0)** ([airc.nist.gov/ai-rmf](https://airc.nist.gov/ai-rmf), [Playbook](https://www.nist.gov/itl/ai-risk-management-framework/nist-ai-rmf-playbook)): Structures risk governance across *Govern, Map, Measure, and Manage*—useful for keeping acceptance gates, evaluation metrics, and sandbox invariants explicit.

### Mandatory Input/Output Controls for `edits: dict[str, str]`

Before applying any proposed replacement to a **workspace snapshot** (never the original repo):

- Canonicalize relative paths and reject absolute paths, `..` traversal, NUL bytes, and symlink escapes.
- Enforce an allowlist/scope check (e.g., reject `.git/`, CI/deployment secrets, or evaluator-owned test harness paths when separate verification is active).
- Bound per-file byte size, total patch bytes, and file count per proposal.
- Keep acceptance user-controlled: present unified diffs and test outcomes; never mutate the original repository automatically.

---

## 2. Docker Sandbox Hardening & Isolation Alternatives

### Baseline Container Hardening (Defensive Profile)

Aligned with [Docker Engine Security](https://docs.docker.com/engine/security/seccomp/), the [Docker `run` CLI reference](https://docs.docker.com/reference/cli/docker/container/run/), [OWASP Docker Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Docker_Security_Cheat_Sheet.html), [CIS Docker Benchmark](https://www.cisecurity.org/benchmark/docker), and [NIST SP 800-190](https://csrc.nist.gov/pubs/sp/800/190/final):

| Control | Docker Flag / Configuration | Defensive Purpose |
| :--- | :--- | :--- |
| Network isolation | `--network none` | Drops external connectivity (loopback only); prevents egress or fetching untrusted packages during tests. |
| Read-only root FS | `--read-only` | Prevents runtime tampering with container binaries and persistent state inside the image layer. |
| Read-only repo mount | `--mount type=bind,src=<snapshot>,dst=/work,readonly` | Guarantees the mounted repository snapshot cannot be mutated by the test process. |
| Bounded ephemeral scratch | `--tmpfs /tmp:rw,noexec,nosuid,nodev,size=256m` (or `--mount type=tmpfs,...,tmpfs-size=...`) | Supports test temp files in memory. Note: `tmpfs` usage counts against the container's `--memory` cgroup limit and can trigger OOM if overfilled. |
| Drop capabilities | `--cap-drop=ALL` | Removes Linux capabilities instead of keeping Docker's default subset (add back only what a test runtime strictly requires, ideally none). |
| No privilege escalation | `--security-opt no-new-privileges=true` | Blocks gaining privileges via `setuid`/`setgid` binaries. |
| Non-root user | `--user <uid>:<gid>` (and non-root `USER` in image) | Avoids running test commands as container UID `0`. |
| Syscall filtering | Default seccomp profile (never `unconfined`) | Filters ~40+ dangerous/obsolete Linux syscalls by default ([Docker seccomp docs](https://docs.docker.com/engine/security/seccomp/)). |
| MAC profile | Default `docker-default` AppArmor profile (on supported Linux) | Restricts mounts, raw sockets, and sensitive paths ([Docker AppArmor docs](https://docs.docker.com/engine/security/apparmor/)). |
| Process limit | `--pids-limit 128` (tune per test suite) | Bounds runaway process/thread creation via Linux cgroups v2 ([kernel cgroup v2 docs](https://docs.kernel.org/admin-guide/cgroup-v2.rst)). |
| CPU & memory limits | `--memory`, `--cpus` (plus runner wall-clock timeout) | Prevents resource starvation of the local host ([resource constraints docs](https://docs.docker.com/engine/containers/resource_constraints/)). |
| Never mount Docker socket | Omit `/var/run/docker.sock` | Mounting the daemon socket grants effective host-level container control. |
| No host namespaces | Avoid `--privileged`, `--network=host`, `--pid=host` | Preserves namespace isolation boundaries. |
| Rootless daemon (Linux) | [Docker Rootless mode](https://docs.docker.com/engine/security/rootless/) | Maps container UID `0` to an unprivileged host UID via user namespaces (`newuidmap`/`newgidmap`), limiting blast radius if the daemon or runtime is compromised. |

> **Snapshot & Writable Test Artifacts:** Because `--read-only` and a `readonly` bind mount block in-place writes (such as `__pycache__`, `.pytest_cache`, or coverage files), configure test runners to disable bytecode/cache writes or direct transient artifacts into a bounded `--tmpfs` mount (e.g., `PYTHONDONTWRITEBYTECODE=1`, `TMPDIR=/tmp`, `pytest -o cache_dir=/tmp/.pytest_cache -p no:cacheprovider`). Note also that on Linux rootless mode, AppArmor profiles for `rootlesskit` may need package/profile configuration, whereas on macOS Docker Desktop executes containers inside a managed Linux VM.

### Isolation Runtime Alternatives

| Option | Isolation Boundary | Shares Host Kernel? | Prerequisites / Trade-offs | Fit for This Project |
| :--- | :--- | :--- | :--- | :--- |
| **Hardened Docker (`runc`)** | Linux namespaces, cgroups v2, seccomp, AppArmor, caps | Yes | Ubiquitous dev UX, fast startup, works on macOS/Linux/Windows. Relies on careful flag discipline and patched host kernel. | **Recommended baseline** (matches [PROJECT_CONTEXT.md](../../PROJECT_CONTEXT.md)). |
| **Podman (rootless)** | Same OCI kernel primitives as `runc`/`crun`, daemonless | Yes | Removes persistent root daemon; supports alternate OCI runtimes. Minor CLI/compatibility quirks with Docker-specific tooling. | **Strong drop-in alternative** for Linux-first environments. |
| **Bubblewrap (`bwrap`)** | Unprivileged Linux namespaces & bind mounts ([GitHub](https://github.com/containers/bubblewrap)) | Yes | Very fast, tiny footprint; **Linux-only** and acts as a low-level building block rather than a complete image/resource boundary on its own. | Optional lightweight helper on Linux; not portable to macOS. |
| **gVisor (`runsc`)** | User-space application kernel (Sentry) + Gofer FS proxy ([gVisor docs](https://gvisor.dev/docs/)) | Heavily intercepted/filtered | Dramatically shrinks direct host-kernel syscall surface without mandatory KVM (supports `systrap` or KVM). Higher syscall overhead; partial Linux syscall compatibility. | **Recommended defense-in-depth upgrade** if running higher-risk/untrusted test suites on Linux. |
| **Kata Containers** | Hardware-virtualized microVM per container/pod ([Kata](https://katacontainers.io/)) | No (dedicated guest kernel) | Strong VM boundary with container UX. Requires `/dev/kvm`; higher memory footprint and slower startup than `runc`. | Good future option for strict multi-tenant or shared CI hosts. |
| **Firecracker** | Minimalist Rust VMM over Linux KVM ([Firecracker](https://firecracker-microvm.github.io/)) | No (dedicated guest kernel) | Fast microVM boot and minimal device emulation surface. Requires Linux `/dev/kvm` and custom orchestration/rootfs management. | Overkill for a single-user local CLI; relevant only if evolving into a hosted sandbox runner. |

---

## 3. State Machines & Durable Event Store (SQLite)

### Why Explicit State Machines Fit Software Repair

A repair run moves through discrete, auditable phases with bounded retries and human-in-the-loop gates. Encoding those states explicitly prevents ad-hoc loops, guarantees every transition is logged before side effects commit, and allows clean crash recovery or deterministic replay with `FixtureModel`.

```mermaid
stateDiagram-v2
    [*] --> Created
    Created --> Snapshotted: copy read-only repo
    Snapshotted --> ContextBuilt: select/index files
    ContextBuilt --> Proposed: Model.propose()
    Proposed --> Validated: schema + path checks pass
    Proposed --> Failed: invalid output / budget exceeded
    Validated --> Tested: Docker test runner (--network none)
    Tested --> AwaitingApproval: test cmd exited 0
    Tested --> Proposed: failed & retries remaining
    Tested --> Failed: failed & budget exhausted
    AwaitingApproval --> Accepted: user approves diff
    AwaitingApproval --> Rejected: user declines
    Created --> Aborted: user cancels
    Snapshotted --> Aborted: user cancels
    Proposed --> Aborted: user cancels
    Tested --> Aborted: user cancels
    Accepted --> [*]
    Rejected --> [*]
    Failed --> [*]
    Aborted --> [*]
```

### SQLite Event Store Design

Grounded in official SQLite documentation and Python 3.12's `sqlite3` module:

- **Write-Ahead Logging (`PRAGMA journal_mode=WAL`):** Allows concurrent reads (e.g., CLI status inspection) while a single writer appends events ([SQLite WAL docs](https://sqlite.org/wal.html), [WAL format](https://sqlite.org/walformat.html)). Pair with `PRAGMA busy_timeout=...` and `PRAGMA foreign_keys=ON`.
- **`STRICT` tables (SQLite >= 3.37.0):** Enforce rigid column types (`INT`, `INTEGER`, `REAL`, `TEXT`, `BLOB`, `ANY`) so malformed payloads fail immediately instead of silently coercing ([SQLite STRICT tables](https://sqlite.org/stricttables.html)).
- **Append-only event log + current-state projection:** Store immutable events keyed by `(workspace_id, seq)` with UTC timestamps, event type, state-from/state-to, idempotency key, and JSON payload (e.g., proposal hash, diff digest, Docker exit code, truncated stdout/stderr hash). Derive or transactionally update the `runs` summary row in the same SQLite transaction.
- **Reproducibility metadata:** Record repository snapshot digest, exact user test command, model identifier/digest, Docker image digest, and schema version so any run can be audited or replayed offline.
- **Defensive invariants:**
  - Persist state transition intent before launching Docker or calling Ollama; recover orphaned `Tested`/`Proposed` runs on restart.
  - Bound retries, total steps, elapsed wall-clock time, and stored log size.
  - Never transition to `Accepted` without an explicit user confirmation event.

### State Machine & Workflow Alternatives

| Approach | Strengths | Trade-offs | Fit for This Project |
| :--- | :--- | :--- | :--- |
| **Stdlib `Enum` + transition dict + SQLite** | Zero extra runtime deps; trivial to test, type-check, and audit; exact fit for append-only event log. | No built-in visualizer or distributed worker runtime. | **Recommended baseline** for CLI-first MVP. |
| **`python-statemachine`** ([docs](https://python-statemachine.readthedocs.io/)) | Clean declarative statecharts, guards, callbacks; includes an official [SQLite approval workflow example](https://python-statemachine.readthedocs.io/en/latest/pages/examples/sqlite_approval_workflow.html). | Adds dependency and small abstraction layer; persistence hooks still need explicit transaction discipline. | **Good alternative** if states grow hierarchical/parallel. |
| **`transitions`** ([GitHub](https://github.com/pytransitions/transitions)) | Mature, lightweight, supports hierarchical state machines (HSMs) and graph rendering. | Less native typed-dataclass/async ergonomics than newer libraries; persistence is bring-your-own. | Viable alternative to `python-statemachine`. |
| **Pydantic Graph** ([docs](https://ai.pydantic.dev/graph/)) | Strongly typed Python nodes/edges; pairs naturally with Pydantic v2 models. | Tighter coupling to the Pydantic AI ecosystem; adds async graph ceremony for a simple linear/retry loop. | Consider if adopting Pydantic AI later. |
| **DBOS (Python + SQLite)** ([docs](https://docs.dbos.dev/), [quickstart](https://docs.dbos.dev/python/quickstart), [GitHub](https://github.com/dbos-inc/dbos-transact-py)) | Durable execution backed directly by SQLite locally (or Postgres in prod); automatic step checkpointing/resume with no external server. | Decorator/runtime model takes over execution control; heavier than a plain event table for simple CLI repair runs. | **Strong alternative** if long-running multi-agent crashes/resumes become critical. |
| **LangGraph** ([docs](https://docs.langchain.com/langgraph/)) | Built-in checkpointing, interrupts (human-in-the-loop), and stateful multi-agent graphs. | Large dependency graph and framework lock-in; unnecessary for a bounded repair loop. | Defer unless multi-agent orchestration justifies framework weight. |
| **Temporal Python SDK** ([docs](https://docs.temporal.io/develop/python), [API ref](https://python.temporal.io/)) | Gold-standard distributed durable execution, retries, timers, replay testing. | Requires a Temporal server/cluster—violates lightweight single-process local-first simplicity. | Not recommended for local CLI MVP. |

---

## 4. Agent Frameworks & Local Model Interface

### Workflow-First Design Principle

Anthropic's [Building Effective Agents](https://www.anthropic.com/engineering/building-effective-agents) draws a key distinction between:

- **Workflows:** Predefined code paths orchestrating LLM calls and tools (predictable, auditable, easy to debug).
- **Agents:** Loops where the model dynamically chooses tools and control flow.

Its primary engineering guidance aligns directly with this repository: **start with direct API calls and simple, composable code patterns** (such as an *evaluator-optimizer* loop where the deterministic Docker test runner—not a second LLM—is the evaluator), expose reasoning/state transparently, and design narrow, strictly typed tool/data interfaces inspired by Agent-Computer Interfaces (ACI).

### Alignment with `lie.model` & Ollama

- **Python 3.12 `typing.Protocol` vs. Pydantic v2:** `Model` uses structural subtyping (`Protocol`) for adapter interchangeability (`FixtureModel`, `OllamaModel`, future mocks). Pydantic's `model_json_schema()` works on concrete data models (`Proposal`), not arbitrary `Protocol` fields—keep data schemas (`Proposal`) and adapter interfaces (`Model`) cleanly separated (if a `Protocol` ever lives on a `BaseModel`, it requires `arbitrary_types_allowed=True` and custom schema hooks like `WithJsonSchema`).
- **Ollama local API & structured outputs** (Ollama docs: local REST API at `http://localhost:11434/api`):
  - **Loopback security:** Ollama binds to `127.0.0.1:11434` by default and has **no built-in inbound authentication or TLS**. Keep `OllamaModel` pinned to loopback; never bind `0.0.0.0` without an authenticating reverse proxy or firewall rules.
  - **Constrained JSON output:** Pass `format=Proposal.model_json_schema()` to `/api/chat` (or `ollama.chat(...)`) and validate the response with `Proposal.model_validate_json(response.message.content)`. Keep parsing strict so malformed or truncated responses trigger a clean validation failure rather than partial edits.
  - **Local embeddings:** `POST /api/embed` supports local embedding models (e.g., `nomic-embed-text`, `mxbai-embed-large`) for optional Tier 3 semantic retrieval without paid calls.

### Agent Framework Alternatives

| Option | Core Model | Local/Ollama Support | Trade-offs | Fit for This Project |
| :--- | :--- | :--- | :--- | :--- |
| **Custom minimal loop + Pydantic v2 + `Protocol`** | Explicit Python workflow driving `Model.propose(...)` and Docker tests | Native (direct HTTP / `ollama` client, loopback) | Zero framework overhead, full transparency, trivial fixture testing, matches `lie.model`. | **Recommended baseline.** |
| **Pydantic AI** ([docs](https://ai.pydantic.dev/)) | Typed Python agents, structured outputs, dependency injection, tool validation | Supports OpenAI-compatible/Ollama endpoints | Clean type safety; adds framework layer and abstractions not yet needed by `lie.model`. | **Best lightweight upgrade** if multi-tool agent loops are added. |
| **LangGraph** ([docs](https://docs.langchain.com/langgraph/)) | Stateful cyclic graph orchestration with persistence & interrupts | Via LangChain integrations | Rich ecosystem; steep abstraction overhead, heavier dependency tree, faster churn. | Defer unless complex branching workflows require it. |
| **OpenAI Agents SDK** ([docs](https://openai.github.io/openai-agents-python/)) | Minimal primitives (`Agents`, `Handoffs`, `Guardrails`, tracing) | Primarily OpenAI-first; supports custom/compatible endpoints | Clean ergonomics, but tracing/ecosystem biases toward hosted APIs. | Low fit for offline/Ollama-first posture. |
| **`smolagents`** ([docs](https://huggingface.co/docs/smolagents/index)) | Minimalist code-first agents (LLM emits executable Python snippets) | Supports local/LiteLLM/Ollama backends | Compact; **code-as-action** widens execution risk and conflicts with our bounded `dict[str, str]` replacement contract unless heavily sandboxed. | Not recommended for action layer; useful reference only. |
| **SWE-agent** ([docs](https://swe-agent.com/), [GitHub](https://github.com/SWE-agent/SWE-agent)) | Full autonomous GitHub-issue repair agent with curated ACI | Configurable model backends | Proven research reference on concise file viewing/editing/linting feedback loops; too opinionated/autonomous as a direct dependency. | **Study ACI design patterns**; do not embed directly. |

---

## 5. Local Repository Indexing & Context Retrieval

Because local models have tighter context budgets and higher latency than frontier cloud APIs, selecting the smallest high-signal subset of files matters more than indexing everything upfront. A **phased, zero-server** strategy keeps early milestones fast and offline:

1. **Tier 1 — Deterministic Lexical Baseline (MVP):** Snapshot file inventory (respecting `.gitignore` and excluding binary/build directories) + `ripgrep` ([ripgrep.dev](https://ripgrep.dev/), [GitHub](https://github.com/BurntSushi/ripgrep)) for fast symbol/error-string lookup + stack-trace path extraction from Docker test failures.
2. **Tier 2 — Structural AST Repo Map:** Use **Tree-sitter** ([docs](https://tree-sitter.github.io/tree-sitter/), [`py-tree-sitter`](https://github.com/tree-sitter/py-tree-sitter)) to incrementally parse definitions and references, construct a file/symbol reference graph, and run **Personalized PageRank** (seeded by failure-mentioned files) to pack the highest-ranked signatures into a fixed token budget via binary search—the technique documented by Aider's repo map (`aider.chat/docs/repomap`).
3. **Tier 3 — Hybrid Lexical + Vector Search Inside SQLite:** Combine **SQLite FTS5** ([FTS5 docs](https://sqlite.org/fts5.html)) BM25 keyword ranking with optional dense vectors from Ollama `/api/embed` stored in **`sqlite-vec`** ([GitHub](https://github.com/asg017/sqlite-vec)) inside the *same* local SQLite file. Merge ranked lists without score normalization using **Reciprocal Rank Fusion (RRF)** (Cormack, Clarke & Büttcher, SIGIR 2009):

$$\text{RRFscore}(d) = \sum_{r \in R} \frac{1}{k + r(d)}, \quad k = 60$$

where $r(d)$ is the 1-based rank of document $d$ in retrieval list $r$.

### Indexing & Retrieval Alternatives

| Option | Type | Server Needed? | Strengths | Trade-offs | Fit for This Project |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`ripgrep` (`rg`)** | CLI lexical search | No | Blazing fast, `.gitignore`-aware, exact identifier/regex matches. | No structural or semantic awareness. | **Tier 1 baseline.** |
| **Tree-sitter (`py-tree-sitter`)** | Incremental AST parser | No | Multi-language, fault-tolerant (handles broken code), fast queries for repo maps. | Grammar packages per language; syntax-level (not full type resolution). | **Tier 2 recommended.** |
| **SQLite FTS5** | Embedded BM25 full-text index | No | Built into SQLite; zero extra storage files; deterministic lexical ranking. | Requires explicit tokenization/sync strategy; no type/call-graph semantics. | **Tier 2/3 recommended.** |
| **`sqlite-vec`** | Embedded SQLite C extension | No | Keeps vectors (float, int8, binary k-NN) in the single workspace SQLite DB; no extra daemon. | Brute-force k-NN latency grows on very large repos; needs extension loading support in Python's SQLite build. | **Tier 3 recommended** (if semantic search is needed). |
| **Universal Ctags** | Tag/symbol generator | No | Mature multi-language definition index. | Less flexible than Tree-sitter for reference graphs or partial/invalid syntax. | Simple alternative to Tree-sitter for definitions only. |
| **LSP / SCIP** | Compiler-accurate code intelligence ([LSP](https://microsoft.github.io/language-server-protocol/), [SCIP](https://github.com/sourcegraph/scip), [announcement](https://about.sourcegraph.com/blog/scip-announcement)) | Often (per-language server/indexer) | Exact cross-file definitions, types, and references. | Heavy per-language toolchain setup, slow cold starts, version-sensitive inside offline repos. | Defer for targeted opt-in upgrades (e.g., Pyright for Python). |
| **LanceDB** | Embedded columnar vector + FTS DB ([GitHub](https://github.com/lancedb/lancedb)) | No | In-process Python/Rust, built-in FTS, native `RRFReranker` for hybrid search. | Separate storage directory alongside SQLite; extra dependency weight. | Strong alternative if repo/corpus outgrows `sqlite-vec`. |
| **Chroma** | Local/server vector DB ([docs](https://docs.trychroma.com/)) | No (`PersistentClient`) | Simple Python API, supports RRF expressions for multi-query fusion. | Separate persistence layer; heavier than a single SQLite extension for small repos. | Viable alternative for rapid prototyping. |
| **Qdrant** | Vector DB ([docs](https://qdrant.tech/documentation/)) | Yes (Docker/server) or Edge mode | Strong filtering, hybrid search, scales to distributed deployments. | Extra service overhead conflicts with simple CLI-first MVP. | Defer unless multi-user/large-index scale appears. |

---

## 6. Evaluation Harness & Defensive Quality Metrics

### Evaluation Ladder

Evaluate the repair system at three layers, keeping all core CI/regression checks **offline and deterministic**:

1. **Deterministic Fixture Suite (unit/integration):** Run `FixtureModel` end-to-end against known single-file and multi-file bugs (e.g., the `calculator.py` fixture in [ARCHITECTURE.md](../../ARCHITECTURE.md)), plus negative tests verifying rejection of invalid JSON, path traversal, symlink escapes, oversized diffs, retry exhaustion, and interrupted SQLite recovery.
2. **Local Docker Repair Benchmark:** Curate small, ordinary-repair tasks with pinned snapshots, `--network none`, read-only baseline mounts, and **evaluator-owned tests** (`FAIL_TO_PASS` must flip from failing to passing; `PASS_TO_PASS` must remain passing to prevent regressions).
3. **Public Reference Benchmarks (methodology & optional periodic checks):**
   - **SWE-bench & SWE-bench Verified** ([swebench.com](https://www.swebench.com/), [arXiv:2310.06770](https://arxiv.org/abs/2310.06770)): Real-world GitHub issue repair using a layered Docker harness (base, environment, and instance images) and `FAIL_TO_PASS` / `PASS_TO_PASS` verification. *Verified* is a human-validated 500-problem subset.
   - **LiveCodeBench** (contamination-resistant rolling competitive coding benchmark) and **HumanEval** ([GitHub](https://github.com/openai/human-eval), `pass@k` defined in [arXiv:2107.03374](https://arxiv.org/abs/2107.03374)) / **MBPP** ([arXiv:2108.07732](https://arxiv.org/abs/2108.07732)): Useful for comparing raw model code synthesis, but insufficient on their own for repo-level multi-file repair.

### Evaluation Harness Alternatives

| Option | Strengths | Trade-offs | Fit for This Project |
| :--- | :--- | :--- | :--- |
| **Custom `pytest` + Docker harness** | Zero new deps, offline, directly exercises `lie.model`, snapshot, hardened runner, and SQLite event store. | Must maintain local task corpus and reporting scripts. | **Recommended baseline.** |
| **SWE-bench official Docker harness** ([swebench.com](https://www.swebench.com/)) | Standard layered image caching (base/env/instance) and reproducible issue scoring. | Heavy disk/CPU requirements; upstream prebuilt images target `x86_64` (emulation overhead on ARM64). | Optional periodic benchmark when testing stronger local models. |
| **Inspect AI (UK AISI)** ([inspect.aisi.org.uk](https://inspect.aisi.org.uk/)) | Code-first open-source harness with datasets, solvers, sandboxes (Docker/K8s), scorers, log viewer, and packaged `inspect_evals/swe_bench` ([GitHub](https://github.com/UKGovernmentBEIS/inspect_evals)). | Adds evaluation framework dependency; note concurrency guidance (keep parallel Docker containers modest, e.g., `<32`, to avoid Docker subnet/address-pool exhaustion). | **Best external harness upgrade** if adopting standardized safety/capability evals. |

### Metrics to Track (SQLite-Logged per Run)

- **Functional correctness:** Resolution rate (`PASS` on all `FAIL_TO_PASS` and `PASS_TO_PASS` checks); `pass@k` when sampling `k > 1` runs.
- **Protocol & edit reliability:** Schema-validity rate (`Proposal`), path-policy rejection rate, patch locality (lines/files changed vs. gold diff when available).
- **Efficiency & budget:** Steps to resolution, wall-clock test/inference time, prompt context size, timeout/OOM rate.
- **Defensive safety invariant:** Sandbox/policy violation count (target: **`0`** — no mutation of original repo, no network access during tests, no rejected path escaping validation).

### Defensive Evaluation Hygiene

- Separate the agent-visible snapshot from hidden/read-only verification tests so a repair loop cannot pass by weakening or deleting tests.
- Ban network access and time-dependent randomness in fixture tests to reduce flakiness.
- Record model tag/digest, prompt template hash, temperature/seed, and Docker image digest in the event store for reproducible regressions.

---

## 7. Recommended Foundation Stack

| Layer | Recommended Baseline | Primary Alternative | Defer-Until Trigger |
| :--- | :--- | :--- | :--- |
| **Sandbox** | Hardened Docker (`--network none`, `--read-only`, `ro` snapshot mount, `--tmpfs`, `--cap-drop=ALL`, `no-new-privileges`, non-root, seccomp/AppArmor, `--pids-limit`/memory/CPU) | Podman (rootless) or gVisor (`runsc`) | Running higher-risk/multi-tenant test workloads on Linux (add gVisor/Kata). |
| **State & Events** | Python `Enum` + transition table + SQLite (`WAL`, `STRICT` tables, append-only events) | `python-statemachine` or DBOS (SQLite) | Hierarchical states, long-running multi-agent recovery, or parallel workers. |
| **Agent Loop** | Minimal workflow loop using `lie.model` (`Proposal` Pydantic v2 + `Model` `Protocol` + loopback `OllamaModel`) | Pydantic AI | Need for dynamic multi-tool routing beyond bounded repair loop. |
| **Indexing** | Tier 1: `ripgrep` + failure stack traces; Tier 2: `py-tree-sitter` + Personalized PageRank repo map | SQLite FTS5 + `sqlite-vec` (RRF `k=60`); LanceDB | Repos exceeding prompt context budgets or requiring conceptual search. |
| **Evaluation** | Custom `pytest` + Docker fixture/task harness (`FixtureModel` + local `OllamaModel`) | Inspect AI (`inspect_evals/swe_bench`) | Formal benchmarking against public SWE-bench subsets. |

---

## 8. Sources

### Local-First & AI Security / Governance
- Ink & Switch, *Local-First Software*: https://www.inkandswitch.com/local-first/
- OWASP Top 10 for Large Language Model Applications (GenAI Security Project): https://genai.owasp.org/llm-top-10/
- NIST AI Risk Management Framework (AI RMF): https://airc.nist.gov/ai-rmf
- NIST AI RMF 1.0 Playbook: https://www.nist.gov/itl/ai-risk-management-framework/nist-ai-rmf-playbook

### Container Hardening & Sandbox Alternatives
- Docker Rootless Mode: https://docs.docker.com/engine/security/rootless/
- Docker Seccomp Security Profiles: https://docs.docker.com/engine/security/seccomp/
- Docker AppArmor Security Profiles: https://docs.docker.com/engine/security/apparmor/
- Docker Runtime Resource Constraints: https://docs.docker.com/engine/containers/resource_constraints/
- Docker CLI `container run` Reference: https://docs.docker.com/reference/cli/docker/container/run/
- OWASP Docker Security Cheat Sheet: https://cheatsheetseries.owasp.org/cheatsheets/Docker_Security_Cheat_Sheet.html
- NIST SP 800-190, *Application Container Security Guide*: https://csrc.nist.gov/pubs/sp/800/190/final
- CIS Docker Benchmark: https://www.cisecurity.org/benchmark/docker
- Linux Kernel Control Group v2 Documentation: https://docs.kernel.org/admin-guide/cgroup-v2.rst
- gVisor Documentation: https://gvisor.dev/docs/
- Kata Containers: https://katacontainers.io/
- Firecracker MicroVM: https://firecracker-microvm.github.io/
- Podman Documentation: https://docs.podman.io/
- Bubblewrap (`containers/bubblewrap`): https://github.com/containers/bubblewrap

### State Machines, Durable Workflows & SQLite
- SQLite Write-Ahead Logging (WAL): https://sqlite.org/wal.html
- SQLite WAL-Mode File Format: https://sqlite.org/walformat.html
- SQLite `STRICT` Tables: https://sqlite.org/stricttables.html
- Python 3.12 `sqlite3` Module: https://docs.python.org/3.12/library/sqlite3.html
- `python-statemachine` Documentation: https://python-statemachine.readthedocs.io/
- `python-statemachine` SQLite Approval Workflow Example: https://python-statemachine.readthedocs.io/en/latest/pages/examples/sqlite_approval_workflow.html
- `transitions` (`pytransitions/transitions`): https://github.com/pytransitions/transitions
- DBOS Python Documentation: https://docs.dbos.dev/
- DBOS Python Quickstart: https://docs.dbos.dev/python/quickstart
- DBOS Python GitHub (`dbos-transact-py`): https://github.com/dbos-inc/dbos-transact-py
- Temporal Python SDK Guide: https://docs.temporal.io/develop/python
- Temporal Python SDK API Reference: https://python.temporal.io/

### Agent Frameworks, Interfaces & Local Inference
- Anthropic Engineering, *Building Effective Agents*: https://www.anthropic.com/engineering/building-effective-agents
- Pydantic AI Documentation: https://ai.pydantic.dev/
- Pydantic Graph Documentation: https://ai.pydantic.dev/graph/
- Pydantic JSON Schema Concepts: https://docs.pydantic.dev/latest/concepts/json_schema/
- Python 3.12 `typing` Module (`Protocol`): https://docs.python.org/3.12/library/typing.html
- LangGraph Documentation: https://docs.langchain.com/langgraph/
- OpenAI Agents SDK (Python): https://openai.github.io/openai-agents-python/
- Hugging Face `smolagents` Documentation: https://huggingface.co/docs/smolagents/index
- SWE-agent Documentation: https://swe-agent.com/
- SWE-agent Repository: https://github.com/SWE-agent/SWE-agent
- Ollama Documentation (API, structured outputs, embeddings, loopback security): https://docs.ollama.com/

### Code Indexing & Hybrid Retrieval
- `ripgrep` Official Site: https://ripgrep.dev/
- `ripgrep` Repository: https://github.com/BurntSushi/ripgrep
- Tree-sitter Documentation: https://tree-sitter.github.io/tree-sitter/
- `py-tree-sitter` API Documentation: https://tree-sitter.github.io/py-tree-sitter/
- `py-tree-sitter` Repository: https://github.com/tree-sitter/py-tree-sitter
- Aider Repository Map (Tree-sitter + Personalized PageRank): https://aider.chat/docs/repomap
- SQLite FTS5 Extension: https://sqlite.org/fts5.html
- `sqlite-vec` Repository: https://github.com/asg017/sqlite-vec
- Universal Ctags: https://github.com/universal-ctags/ctags
- Language Server Protocol (LSP): https://microsoft.github.io/language-server-protocol/
- SCIP Code Intelligence Protocol: https://github.com/sourcegraph/scip
- Sourcegraph SCIP Announcement: https://about.sourcegraph.com/blog/scip-announcement
- LanceDB Documentation / Repository: https://github.com/lancedb/lancedb
- Chroma Documentation: https://docs.trychroma.com/
- Qdrant Documentation: https://qdrant.tech/documentation/
- Cormack, Clarke & Büttcher (2009), *Reciprocal Rank Fusion outperforms Condorcet and individual rank learning methods* (SIGIR 2009)

### Evaluation Benchmarks & Harnesses
- SWE-bench Official Site (including Verified): https://www.swebench.com/
- Jimenez et al. (2023), *SWE-bench: Can Language Models Resolve Real-World GitHub Issues?*: https://arxiv.org/abs/2310.06770
- Inspect AI (UK AI Security Institute): https://inspect.aisi.org.uk/
- OpenAI HumanEval Repository: https://github.com/openai/human-eval
- Chen et al. (2021), *Evaluating Large Language Models Trained on Code* (`pass@k`): https://arxiv.org/abs/2107.03374
- Austin et al. (2021), *Program Synthesis with Large Language Models* (MBPP): https://arxiv.org/abs/2108.07732
