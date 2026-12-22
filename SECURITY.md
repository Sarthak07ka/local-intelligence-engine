# Security model

Use this release with repositories and test suites you trust. A source file or test can contain instructions aimed at the model or Python code that influences the in-process test harness. Test evidence is observed by the runtime, with discovery counts and per-test outcomes checked. It is suitable for ordinary regressions but is insufficient to certify deliberately deceptive code.

Docker runs a fixed unittest command with a read-only root and snapshot mount, restricted temporary storage, no networking, a non-root UID, dropped capabilities, no-new-privileges and bounded CPU, memory, process count, time and output. Credentials and the daemon socket are outside the container. The daemon and image are trusted components and container isolation has residual kernel and runtime risks. The image is selected by a mutable local tag in this release.

The runtime accepts whole-file edits only for existing snapshotted Python source files. Common test files and directories are excluded from edits. Model output supplies no command arguments. Parser, symlink and filename checks complement private run directories. Baseline and candidate snapshots may contain confidential source, and log redaction is heuristic. Source snapshots do not use full Git ignore semantics or content-based secret scanning. Choose the source directory accordingly.

Use a private state directory, retain only necessary runs, and review exported diffs before applying them. Crash cleanup, whole-patch provenance beyond the local journal, formal security audit and hostile-code attestation remain open.
