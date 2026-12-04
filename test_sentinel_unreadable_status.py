"""An unreadable epistemic status is UNKNOWN, never INFERRED (ledger S36-100).

`SentinelPerceiveAdapter.sentinel_artifact_to_governance_request` used to map an artifact whose `epistemic_status` has
no `.value` to "INFERRED". The Conservation Kernel treats UNKNOWN to INFERENCE as a promotion that needs a named
derivation method and support, so defaulting to INFERRED let an unreadable status skip that check. It now maps to
UNKNOWN, which the kernel's vocabulary and `PerceiveConservationAdapter.EPISTEMIC` both have.

The neighbouring fallbacks ("SENTINEL" for origin, "SYSTEM" for authority) were checked and kept: no stage here gives
either label standing (the kernel is told MACHINE_ORIGINATED and NONE for them, as for any unrecognised word). The last
test pins that reason, so a change that made either label count would fail here.
"""
import pytest

from conftest import ChainArtifact
from perceive_conservation_adapter import PerceiveConservationAdapter
from sentinel_perceive_adapter import SentinelPerceiveAdapter


class _NoValue:
    """A status object with no `.value`: what the adapter cannot read."""


def _request(artifact):
    return SentinelPerceiveAdapter.sentinel_artifact_to_governance_request(artifact, "escalate", {"patient_id": "P001"})


def _value(status):
    return getattr(status, "value", status)


@pytest.mark.parametrize("unreadable", [None, "FACT", _NoValue()], ids=["none", "plain-string", "object"])
def test_an_unreadable_epistemic_status_becomes_unknown_not_inferred(unreadable):
    artifact = ChainArtifact("art-unreadable")
    artifact.metadata.epistemic_status = unreadable
    request = _request(artifact)
    assert request.epistemic_status == "UNKNOWN"
    assert request.epistemic_status != "INFERRED"


def test_the_kernel_is_told_unknown_for_an_unreadable_status():
    artifact = ChainArtifact("art-unreadable-kernel")
    artifact.metadata.epistemic_status = _NoValue()
    proposition = PerceiveConservationAdapter.input_proposition("art-unreadable-kernel", "escalate P001", _request(artifact))
    assert _value(proposition.epistemic_status) == "UNKNOWN"
    assert proposition.metadata["declared_epistemic_status"] == "UNKNOWN"


def test_a_readable_epistemic_status_is_carried_unchanged():
    for status in ("INFERRED", "FACT", "UNKNOWN"):
        assert _request(ChainArtifact(f"art-{status}", epistemic=status)).epistemic_status == status


def test_the_origin_and_authority_fallbacks_give_no_standing_downstream():
    artifact = ChainArtifact("art-unreadable-labels")
    artifact.metadata.origin_status = _NoValue()
    artifact.metadata.authority_status = _NoValue()
    request = _request(artifact)
    assert (request.origin, request.authority) == ("SENTINEL", "SYSTEM")
    proposition = PerceiveConservationAdapter.input_proposition("art-unreadable-labels", "escalate P001", request)
    assert _value(proposition.origin) == "MACHINE_ORIGINATED"
    assert _value(proposition.authority) == "NONE"
