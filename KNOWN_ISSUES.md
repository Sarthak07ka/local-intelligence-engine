# Known issues

- The repair runtime supports trusted UTF-8 Python repositories with existing source and a failing unittest baseline. Arbitrary commands, installing dependencies in the workspace, adding files and full Git ignore matching are out of scope in the current runtime.
- Docker bind mounts require the host source directory to be shared with the Docker VM. Colima shares `$HOME` by default, so state or test temp directories under `/private/var/folders` (the macOS default for pytest and Node `os.tmpdir()`) cannot be mounted; set `TMPDIR` under `$HOME` or configure additional Colima mounts. Remote Docker daemons and non-unix `DOCKER_HOST` endpoints are not used.
- Pause and cancellation are cooperative at step boundaries. A model or Docker call can finish before the request is observed. Deliberate process termination can leave a container requiring cleanup.
- Test outcomes come from in-process unittest discovery and should be regarded as regression evidence, with the trust assumptions in SECURITY.md.
- The hosted adapter uses explicit endpoint configuration and estimated per-run budgets. Provider streaming, account budget enforcement, discovery and live external verification remain pending.
- The workflow scheduler coordinates user-authored repair graphs. An independent advisory review can be run from the CLI. Automatic team planning and coordinated multi-model review remain pending.
- Research works with direct HTTPS and local UTF-8 inputs, with excerpts and reports. Search providers, PDF processing, contradiction detection and automated synthesis remain pending.
- The workspace is a browser interface. Native Tauri packaging, side-by-side diffs, integrated terminal, visual checkpoint rollback, and additional settings screens remain pending.

## Repository study

- Study is static: it never runs tests or applies the draft patch. Moving a draft into an isolated apply-and-test flow is a separate checkpoint and is not implemented.
- Modules are directory-based heuristics, and the shortlist ranking combines goal terms with structural signals rather than a semantic code graph. Small or oddly laid-out repositories can group files coarsely.
- Map limits are 4,000 files, 64 KB per file and 8 MB of mapped text. Full reads are limited to 8 files, 24 KB per file and 26,000 characters in aggregate. Files or modules beyond these limits are reported as skipped or truncated to profiles, not silently analyzed.
- Cached module summaries are keyed by model name, module name and module content digest. Switching model name or changing module files re-summarizes affected modules; prompt or option changes require bumping the cache version in `src/lie/study_cache.py`. Completed study job status and results live in API memory and disappear on server restart, although the module summary cache persists on disk.
- Sensitive-file exclusion is filename- and path-based plus binary detection. It is not content-based secret scanning; choose the studied directory accordingly.
