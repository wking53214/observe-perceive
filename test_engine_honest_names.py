"""Honest names for the z-score engine and the fusion step (ledger DR-G3-005).

`RiskAdapters.bayesian` has no prior, no likelihood and no posterior: it scores z-score deviation from age-band norms.
`BayesianFusion` is a confidence-weighted average (a linear opinion pool) with a syndrome floor. Both now carry honest
names, `RiskAdapters.zscore_deviation` and `ConfidenceWeightedFusion`. The old names stay as aliases, and the engine
key "bayesian" stays, so no caller and no stored record breaks. These tests fail on the code before the rename (the new
names did not exist) and pin that the aliases are the same objects.
"""
from datetime import datetime, timezone

import observe_consolidated
from observe_consolidated import BayesianFusion, ObserveClinicalEngine, RiskAdapters, RiskOutput, VitalsSnapshot


def _vitals(hr=100, o2=97.0, age=24):
    return VitalsSnapshot(patient_id="P-names", timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc), heart_rate=hr,
                          oxygen_saturation=o2, respiratory_rate=24, temperature=37.0, context={"age_months": age})


def test_the_honest_names_exist():
    assert callable(RiskAdapters.zscore_deviation)
    assert hasattr(observe_consolidated, "ConfidenceWeightedFusion")
    assert callable(observe_consolidated.ConfidenceWeightedFusion.fuse)


def test_the_old_names_are_aliases_of_the_new_ones():
    assert RiskAdapters.bayesian is RiskAdapters.zscore_deviation
    assert BayesianFusion is observe_consolidated.ConfidenceWeightedFusion


def test_the_engine_table_uses_the_new_name_under_the_unchanged_key():
    assert ObserveClinicalEngine.ENGINE_MAP["bayesian"] is RiskAdapters.zscore_deviation


def test_the_alias_scores_exactly_as_the_new_name_and_keeps_the_engine_name():
    for hr, o2, age in ((100, 97.0, 24), (190, 82.0, 12), (45, 99.0, 60)):
        new = RiskAdapters.zscore_deviation(_vitals(hr, o2, age))
        old = RiskAdapters.bayesian(_vitals(hr, o2, age))
        assert new.engine_name == old.engine_name == "bayesian"
        assert (new.risk_score, new.confidence, new.triggered_rules) == (old.risk_score, old.confidence, old.triggered_rules)


def test_the_fusion_alias_fuses_exactly_as_the_new_name():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    outputs = [RiskOutput("heuristic", 0.6, 0.9, {"stable": 0.1, "caution": 0.2, "warning": 0.5, "critical": 0.2}, [], now),
               RiskOutput("bayesian", 0.2, 0.85, {"stable": 0.6, "caution": 0.3, "warning": 0.1, "critical": 0.0}, [], now)]
    assert observe_consolidated.ConfidenceWeightedFusion.fuse(outputs) == BayesianFusion.fuse(outputs)


def test_the_docstrings_say_what_the_code_is_and_name_the_old_name():
    adapter_doc = RiskAdapters.zscore_deviation.__doc__
    fusion_doc = observe_consolidated.ConfidenceWeightedFusion.__doc__
    assert "not Bayesian" in adapter_doc and "formerly named `bayesian`" in adapter_doc
    assert "not Bayesian" in fusion_doc and "formerly named `BayesianFusion`" in fusion_doc
    assert "linear opinion pool" in fusion_doc
