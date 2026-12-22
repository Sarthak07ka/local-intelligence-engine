# Benchmark protocol

The calculator fixture is a reproducible fail-to-pass smoke test. Run `LIE_REQUIRE_DOCKER=1 pytest -q` and `lie debug fixtures/calculator "Repair addition" --fixture-model`. The journal captures baseline and candidate test observations. The deterministic adapter measures fixture behavior only. Comparative model, resource and recovery benchmarks require additional fixtures and a controlled environment.
