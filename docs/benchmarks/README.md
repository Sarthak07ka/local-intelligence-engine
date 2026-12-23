# Verification and measurement

| Scenario | Observed |
|---|---|
| Baseline to repair | Linux Docker fixture, two failing then two passing tests, one proposed change and verified patch awaiting approval |
| Recovery | Linux Docker fixture resumes after an injected interruption between proposal and sandbox verification |
| Workflow | Two sequentially dependent isolated fixture repairs took about 0.67 and 0.70 seconds on one GitHub runner |
| Browser | Two Playwright tests passed in 8.5 seconds in the duplicator branch CI run |
| Test suite | Duplicator branch CI reported 138 passed and 90 subtests passed in 25.96 seconds, with one dependency deprecation warning |
| Local model | `qwen3:8b` produced a correct structured proposal in 17.14 seconds in one warm/cold-uncontrolled host run. The 1.5B model produced an invalid path and incorrect arithmetic in one trial. |
| CLI search | One Apple Silicon run measured 0.55 seconds elapsed and 38,928,384 bytes maximum RSS with `/usr/bin/time -l`. This includes interpreter startup. |

Sources include the [workflow Docker run](https://github.com/Sarthak07ka/local-intelligence-engine/actions/runs/51239949407) and [duplicator CI run](https://github.com/Sarthak07ka/local-intelligence-engine/actions/runs/51240367264).

```sh
LIE_REQUIRE_DOCKER=1 pytest -q
lie debug fixtures/calculator "Repair addition" --fixture-model
lie workflow fixtures fixtures/repair-workflow.json
npm --prefix desktop run build
npm --prefix desktop test
/usr/bin/time -l lie search fixtures/calculator add --limit 1
```

These are smoke measurements. Use larger labeled fixtures, repeated warm and cold runs, recorded hardware and model versions, and paired single-model/multi-model tasks before comparing architectures.

With local `all-minilm` installed, `lie search fixtures/calculator 'combine two numbers' --embedding-model all-minilm` returned `calculator.py:1–2` as the first result in one host run. The CLI uses local Ollama embeddings, cached SQLite vectors, and reciprocal-rank fusion. The installed Python build has no SQLite extension-loading method, so this bounded implementation computes cosine ranking with the standard library. The result is a smoke check rather than a retrieval accuracy measurement.

The integrated code at `11883d4` produced `181 passed, 1 warning, 90 subtests passed in 31.68s` in the [Linux CI recovery run](https://github.com/Sarthak07ka/local-intelligence-engine/actions/runs/51242918039). Its browser suite reported `2 passed (8.0s)`. The test harness killed an actual CLI process, reopened its journal and verified a repair inside Docker with the original run ID.
