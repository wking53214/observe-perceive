"""A translation of epistemic status keeps or lowers confidence, never raises it (ledger S36-100).

Six repositories label claims with their own words; `PerceiveConservationAdapter.EPISTEMIC` translates them into the
Conservation Kernel's vocabulary. These tests hold the rule in docs/EPISTEMIC_VOCABULARIES.md: only a word that already
names a strong status reaches the kernel's strong tier, any other word becomes UNKNOWN, and the doc's table is the
code's table.
"""
from pathlib import Path
from types import SimpleNamespace

import pytest
from conservation_kernel import EpistemicStatus
from conservation_kernel.verifier import STRONG_EPISTEMIC

from perceive_conservation_adapter import PerceiveConservationAdapter

TABLE = PerceiveConservationAdapter.EPISTEMIC
STRONG = {status.value for status in STRONG_EPISTEMIC}

# Each repository's own words, copied from its main (see the doc for the file and commit).
VOCABULARIES = {
    "Governance_Gateway": ["FACT", "INFERENCE", "ASSUMPTION", "RECOMMENDATION", "DECISION", "UNKNOWN"],
    "TIE": ["EXPLICIT", "INFERRED", "UNKNOWN", "CONFLICTED"],
    "GEMS": ["EXPLICIT", "INFERRED", "UNKNOWN", "CONFLICTED"],
    "CCC": ["HISTORICAL_RECORD", "EVIDENCE", "INFERENCE", "INTERPRETATION", "SIMULATION", "THEORY", "UNKNOWN",
            "CONFLICTED"],
    "WARDEN": ["CONFIRMED", "REASONED", "UNKNOWN"],
    "ZTS": ["KNOWN", "UNKNOWN", "INVALID"],
}


def _kernel_status(word):
    request = SimpleNamespace(epistemic_status=word, origin="UNKNOWN", authority="NONE", context={})
    return PerceiveConservationAdapter.input_proposition("a1", "content", request).epistemic_status.value


def test_every_target_is_a_kernel_status():
    assert set(TABLE.values()) <= {status.value for status in EpistemicStatus}


def test_only_a_word_that_names_a_strong_status_reaches_the_strong_tier():
    raised = {word: target for word, target in TABLE.items() if target in STRONG and word != target}
    assert raised == {}


def test_a_declared_claim_is_an_assumption_not_an_observation():
    assert _kernel_status("EXPLICIT") == "ASSUMPTION"


@pytest.mark.parametrize("repo,word", [(repo, word) for repo, words in VOCABULARIES.items() for word in words])
def test_each_repositorys_words_land_on_the_table_or_unknown(repo, word):
    status = _kernel_status(word)
    assert status == TABLE.get(word, "UNKNOWN")
    assert status not in STRONG or status == word


def test_the_doc_table_is_the_code_table():
    doc = (Path(__file__).parent / "docs" / "EPISTEMIC_VOCABULARIES.md").read_text(encoding="utf-8")
    rows = {line.split("`")[1]: line.split("`")[3] for line in doc.splitlines()
            if line.startswith("| `") and line.count("`") == 4}
    assert rows == TABLE
