import pytest

from lie.gateway import LocalGateway
from lie.model import FixtureModel, ModelError


class Unavailable:
    def propose(self, goal, files, failure):
        raise ModelError("simulated provider failure")


def test_gateway_falls_back_to_explicit_local_candidate():
    models = {"unavailable": Unavailable(), "local": FixtureModel()}
    gateway = LocalGateway(list(models), models.__getitem__)
    result = gateway.propose(
        "Repair addition", {"calculator.py": "    return a - b"}, "FAIL"
    )
    assert result.edits == {"calculator.py": "    return a + b"}
    assert gateway.last_attempts == [
        {"model": "unavailable", "result": "provider_error"},
        {"model": "local", "result": "proposal"},
    ]


def test_gateway_exhaustion_has_no_implicit_paid_fallback():
    gateway = LocalGateway(["first", "second"], lambda name: Unavailable())
    with pytest.raises(ModelError, match="Configured local models failed"):
        gateway.propose("Repair addition", {}, "FAIL")
    assert len(gateway.last_attempts) == 2


@pytest.mark.parametrize(
    "models", [[], ["same", "same"], ["example:cloud"], ["example/model"]]
)
def test_rejects_unapproved_routes(models):
    with pytest.raises(ValueError):
        LocalGateway(models)
