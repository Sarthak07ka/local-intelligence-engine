# Known issues

- The repair runtime supports trusted UTF-8 Python repositories with existing source and a failing unittest baseline. Arbitrary commands, installing dependencies in the workspace, adding files and full Git ignore matching are out of scope in the current runtime.
- Pause and cancellation are cooperative at step boundaries. A model or Docker call can finish before the request is observed. Deliberate process termination can leave a container requiring cleanup.
- Test outcomes come from in-process unittest discovery and should be regarded as regression evidence, with the trust assumptions in SECURITY.md.
- The hosted adapter uses explicit endpoint configuration and estimated per-run budgets. Provider streaming, account budget enforcement, discovery and live external verification remain pending.
- The workflow scheduler coordinates user-authored repair graphs. An independent advisory review can be run from the CLI. Automatic team planning and coordinated multi-model review remain pending.
- Research works with direct HTTPS and local UTF-8 inputs, with excerpts and reports. Search providers, PDF processing, contradiction detection and automated synthesis remain pending.
- The workspace is a browser interface. Native Tauri packaging, side-by-side diffs, integrated terminal, visual checkpoint rollback, and additional settings screens remain pending.
