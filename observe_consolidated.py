"""
OBSERVE Clinical AI System - Consolidated (v2)
================================================

Complete pediatric risk assessment system.
Merges: observe_engine, clinical_policy, all 6 adapters, audit, and scheduler.

INCORPORATES ALL SESSION FIXES:
- Trajectory: per-minute time units, momentum initialization, proper regime distributions
- Heuristic: data-completeness confidence, age-adjusted norms, proper regime distributions
- Drift: None-safe early exit, explicit critical floor
- Behavioral: independent dangerous pattern detection, alert=None handling
- Z-score deviation (formerly named Bayesian): age-group lookup, module-level imports, continuous deviation weight
- Adversarial: streak detection, time-aware thresholds, float-safe comparisons
- Scheduler/Queue/Store: retry-requeue, CancelledError handling, TTL eviction, deep-copy export

Single-file deployment.
"""

from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import math
import os
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass, field, asdict, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from uuid import uuid4
import copy

from cassette import label as cassette_label, optional_member as cassette_optional_member
from governance_contracts import compute_state_commitment
from kalman_trajectory import PatientKalmanTracker
from logic_stamp import logic_digest, module_logic_digest
from log_redaction import patient_tag
import cassette as _cassette_module
import kalman_trajectory as _kalman_module
import logic_stamp as _logic_stamp_module
import sys as _sys


logger = logging.getLogger("OBSERVE")

# ============================================================================
# ENUMS & DATA CONTRACTS
# ============================================================================

class OperationalRegime(Enum):
    STABLE = "stable"
    CAUTION = "caution"
    WARNING = "warning"
    CRITICAL = "critical"

#: STABLE < CAUTION < WARNING < CRITICAL, named once so the fault overlay can
#: take a maximum without re-deriving the order from band shapes.
class _Marker:
    """A named sentinel that survives copy and is never equal to a real value."""
    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return self.name


_ABSENT = _Marker("<nothing was tracked>")   # a snapshot of a subject that had no state of this kind
_DROP = _Marker("<could not be copied>")     # a tracker that could not be snapshotted: it restarts on rollback

_REGIME_SEVERITY = {
    OperationalRegime.STABLE: 0,
    OperationalRegime.CAUTION: 1,
    OperationalRegime.WARNING: 2,
    OperationalRegime.CRITICAL: 3,
}


def _max_severity(*regimes: OperationalRegime) -> OperationalRegime:
    """The most severe of the given regimes."""
    return max(regimes, key=lambda r: _REGIME_SEVERITY[r])

class JobStatus(Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    # NOTE: 'reconciled' was removed as a JobStatus value — reconciliation is
    # tracked independently by ProvisionalStore (is_provisional/reconciled_at),
    # which is the correct ownership boundary. A job is COMPLETED or FAILED;
    # whether its provisional verdict has been reconciled is a separate concern.

@dataclass(frozen=True)
class VitalsSnapshot:
    patient_id: str
    timestamp: datetime
    heart_rate: float
    oxygen_saturation: float
    respiratory_rate: float
    temperature: float
    context: Dict[str, Any] = field(default_factory=dict)

@dataclass
class RiskOutput:
    engine_name: str
    risk_score: float
    confidence: float
    regime_classification: Dict[str, float]
    triggered_rules: List[str]
    timestamp: datetime
    debug_info: Dict[str, Any] = field(default_factory=dict)  # FIX: diagnostic floats here, not triggered_rules
    abstained: bool = False  # True when the engine had no data to assess (excluded from fusion,
    # so a chorus of "no data" abstentions can't dilute a real high-confidence detection)

@dataclass
class FusedVerdict:
    risk_score: float
    regime: OperationalRegime
    confidence: float
    entropy: float
    active_engines: List[str]
    triggered_rules: List[str]
    timestamp: datetime
    audit_hash: str = ""
    decision_fingerprint: str = ""  # FIX(WS2c): reproducible hash of the decision payload
    # (inputs+outputs, NO wall-clock). Identical recorded inputs -> identical fingerprint
    # across runs/processes. Distinct from audit_hash, which is the ledger's chained,
    # timestamped, position-bound hash (tamper-evident, intentionally NOT reproducible).
    escalation_required: bool = False  # True only for THIS evaluation's NEW escalation
    # (regime may remain WARNING/CRITICAL on later calls due to escalation_locked
    # cooldown even when escalation_required=False on those calls)
    parameter_set_version: str = ""  # PARAMETER_SET_VERSION active when this verdict was produced
    predecessor_state_commitment: str = ""  # the subject's previous state_commitment, "" for its first
    state_commitment: str = ""  # governance_contracts.compute_state_commitment over verdict_state(),
    # chained per subject through predecessor_state_commitment; recorded in the audit entry
    validation_faults: List[str] = field(default_factory=list)  # validate()'s faults; non-empty iff unassessable
    escalation_kind: str = ""  # "new_escalation" (up into WARNING or CRITICAL from below), "severity_increase" (an
    # already-escalated patient moves to a HIGHER regime), "de_escalation" (the reported regime fell), or "".
    # A severity increase is a new escalation event: escalation_required is True and this says why it is not a repeat.
    previous_regime: str = ""  # the regime tracked before this reading ("" when there was none): what an
    # escalation or de-escalation moved from, so two events for one patient stay distinguishable
    unassessable: bool = False  # True iff at least one channel of this reading failed validate().
    # With active_engines non-empty the verdict assesses the VALID channels only, floored at
    # WARNING and never below the tracked regime; with active_engines == [] nothing was scored.

@dataclass
class ScheduledJob:
    patient_id: str
    vitals_snapshot: Dict[str, Any]
    job_id: str = field(default_factory=lambda: str(uuid4())[:8])
    status: JobStatus = JobStatus.QUEUED
    retry_count: int = 0
    max_retries: int = 3
    final_result: Optional[Dict[str, Any]] = None

# ============================================================================
# CLINICAL POLICY: AGE-ADJUSTED PEDIATRIC NORMS
# ============================================================================

# PROVISIONAL EVIDENCE-BASED PROXIES -- NOT CLINICALLY VALIDATED. They stand in until a pediatric clinician signs off.
# Heart rate, respiratory rate and fever were re-derived (Nov 2026) from published references; o2_low and the other
# fever limits were reviewed and left as they were. Sources:
#   Fleming et al., Lancet 2011;377:1011 (web appendix, tables 4-5): centiles of heart and respiratory rate in healthy
#     children. A limit is placed so that a healthy child anywhere in the group is flagged by rate alone about 1% of
#     the time or less (1st / 99th centile across the group's age span).
#   Goldstein et al., Pediatr Crit Care Med 2005;6:2 (consensus): infant tachycardia >180, bradycardia <90-100.
#   AAP, Pediatrics 2021;148:e2021052228: fever in a baby under 2 months is 38.0 C or above (the rule below uses ">",
#     so the limit is 37.9 to catch a reading of exactly 38.0).
#   WHO fast-breathing cutoffs (>=60 under 2 months, >=50 at 2-11 months, >=40 at 1-5 years) as a cross-check.
# The old low heart-rate limit RAISED with age (80, 90, 95, 100), the wrong way round: heart rate falls with age, so a
# healthy 8-year-old at 85 was flagged bradycardic. The old single "child" row (3 to 18 years, where the 1st centile falls
# from 70 to 43) was split on 2026-11-23 into preschool (3 to <6 y), school (6 to <12 y) and adolescent (12 y and up), each
# placed by the same 1%-or-less rule over its own span. Two limits are held up by the faulted-channel placeholders (HR 110, RR 25
# must sit inside every window, see clinical_settings): adolescent hr_high is 115 (Fleming 99th: 108; Goldstein: >110) and
# adolescent rr_high is 26 (Fleming 99th: 23; Goldstein: >14). Both are LESS sensitive than the evidence; moving them needs the
# placeholders moved too.
PEDIATRIC_NORMS = {
    "neonatal": {"hr_high": 180, "hr_low": 90, "rr_high": 60, "o2_low": 90, "temp_high": 37.9},
    "infant":   {"hr_high": 175, "hr_low": 90, "rr_high": 60, "o2_low": 90, "temp_high": 39.0},
    "toddler":  {"hr_high": 150, "hr_low": 75, "rr_high": 45, "o2_low": 91, "temp_high": 39.0},
    "preschool": {"hr_high": 135, "hr_low": 65, "rr_high": 33, "o2_low": 92, "temp_high": 39.5},   # 3 to <6 years
    "school":   {"hr_high": 125, "hr_low": 50, "rr_high": 27, "o2_low": 92, "temp_high": 39.5},    # 6 to <12 years
    "adolescent": {"hr_high": 115, "hr_low": 45, "rr_high": 26, "o2_low": 92, "temp_high": 39.5},  # 12 years and up
    "generic":  {"hr_high": 160, "hr_low": 50, "rr_high": 40, "o2_low": 91, "temp_high": 39.0},
}

# FIX: explicit named threshold (was a fragile/magic 2.0 in z-score comparisons).
# DriftThresholds.DRIFT_SIGMA in the original spec — baseline shift exceeding this
# many standard deviations from recent rolling history triggers a drift signal.
DRIFT_SIGMA_THRESHOLD = 2.0


# ============================================================================
# INPUT VALIDATION (FIX, WS2 / red-team R1+R2): non-finite + impossible vitals
# ============================================================================
# Physical-plausibility bounds. These are ENGINEERING guards, not clinical norms:
# a value outside them is a data-integrity / sensor fault, never a clinical state.
# Bounds are deliberately generous (e.g. infant SVT can exceed 250 bpm). Exact
# limits carry low clinical-judgment content but remain open to clinician review.
VITALS_PHYSICAL_BOUNDS = {
    "heart_rate": (0.0, 350.0),
    "oxygen_saturation": (0.0, 100.0),
    "respiratory_rate": (0.0, 150.0),
    "temperature": (20.0, 45.0),
}

# ============================================================================
# CALIBRATION SURFACE (ported from OBSERVE, finding I-3)
# ============================================================================
# Named so there is one source of truth for each value the core's decision
# path is tuned by, and so PARAMETER_SET_VERSION (below) changes whenever any
# of them changes. The entropy trigger for the heavy engine set and the
# hard-rule risk threshold are not here: they belong to the cassette, so the
# cassette's name and version are bound into every decision payload instead.
REGIME_DISTRIBUTION_BANDS = (
    # (inclusive lower risk bound, {regime: probability}); descending, the last is the floor band
    (0.75, {"stable": 0.05, "caution": 0.10, "warning": 0.25, "critical": 0.60}),
    (0.50, {"stable": 0.10, "caution": 0.20, "warning": 0.55, "critical": 0.15}),
    (0.25, {"stable": 0.35, "caution": 0.50, "warning": 0.12, "critical": 0.03}),
    (0.00, {"stable": 0.88, "caution": 0.08, "warning": 0.03, "critical": 0.01}),
)
REGIME_CRITICAL_FLOOR_DEFAULT = 0.01  # regime_distribution: critical never reaches exactly zero
DRIFT_CRITICAL_FLOOR = 0.02           # the drift adapter's stricter floor
ESCALATION_DWELL_THRESHOLD = 2        # consecutive confirming readings before a regime change
ESCALATION_LOCK_SECONDS = 300         # post-escalation cooldown (also the fault-page dedup window)
# How many of a patient's readings (the current one included) make a repeat of a hard rule, for a cassette that does not
# say. A hard rule that fires on one reading may be a sensor artefact and is judged as the fusion judges it; the same
# rule firing again within this window, or accompanied by another abnormal channel, is not an artefact and holds the
# regime at WARNING whatever the fusion says. Counted in readings, not seconds, so it does not depend on how often a unit
# samples. The domain's own value (the cassette's hard_rule_confirm_window, a clinician setting) takes precedence. Branch
# logic, like the rest of evaluate's: attested by the source revision, not by PARAMETER_SET.
HARD_RULE_CONFIRM_WINDOW = 3
# Fault overlay (ported from OBSERVE, T2b): how the core reasons about a reading
# with a faulted channel. Each floor is the bottom of the REGIME_DISTRIBUTION_BANDS
# band its regime wins, so a floored verdict's risk and regime agree.
REGIME_RISK_FLOOR = {"stable": 0.0, "caution": 0.25, "warning": 0.50, "critical": 0.75}
UNASSESSABLE_CONFIDENCE_PENALTY = 0.5  # multiplies fused confidence when any channel is faulted


def validate_vitals(vitals: "VitalsSnapshot") -> List[str]:
    """Return a list of data-integrity faults; empty list means all channels usable.

    Closes the silent-failure class found in red-team R1/R2: every comparison
    against NaN is False, so a NaN/Inf (or physically impossible) reading bypassed
    every threshold check and scored as a confident 'stable'. A reading we cannot
    trust must never be scored as healthy.
    """
    faults: List[str] = []
    for field_name, (lo, hi) in VITALS_PHYSICAL_BOUNDS.items():
        val = getattr(vitals, field_name, None)
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(val):
            faults.append(f"{field_name}={val!r} is not a finite number")
        elif not (lo <= val <= hi):
            faults.append(f"{field_name}={val} outside physical range [{lo}, {hi}]")
    return faults


# Context keys whose values feed numeric comparisons/arithmetic in the engines.
# A non-numeric or non-finite value here must not crash scoring or silently
# corrupt it; it is dropped (treated as absent, which every engine handles).
# Scalar numeric context keys mapped to their physical bounds (None = no range
# check, only finiteness). Physiological keys reuse the same bounds as vitals so
# an impossible previous/baseline reading cannot skew the score.
_NUMERIC_CONTEXT_SCALAR_BOUNDS: Dict[str, Optional[Tuple[float, float]]] = {
    "age_months": (0.0, 1500.0),          # 0 to ~125 years, generous upper bound
    "time_delta_seconds": (0.0, 1.0e9),   # non-negative elapsed time
    "previous_o2": (0.0, 100.0),
    "baseline_o2": (0.0, 100.0),
    "previous_hr": (0.0, 350.0),
    "baseline_hr": (0.0, 350.0),
    "previous_rr": (0.0, 150.0),
    "previous_temp": (20.0, 45.0),
}
# List-of-number context keys mapped to per-element bounds (None = finiteness only):
_NUMERIC_CONTEXT_LIST_BOUNDS: Dict[str, Optional[Tuple[float, float]]] = {
    "history_o2": (0.0, 100.0),
    "recent_o2_readings": (0.0, 100.0),
    "history_hr": (0.0, 350.0),
}


def _finite_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def sanitize_context(
    context: Dict[str, Any],
    scalar_bounds: Optional[Mapping[str, Optional[Tuple[float, float]]]] = None,
    list_bounds: Optional[Mapping[str, Optional[Tuple[float, float]]]] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """Return a cleaned copy of `context` plus a list of notes about what was
    dropped or coerced.

    Closes red-team R-CTX (context was an unvalidated trust boundary). The prior
    pass hardened the VITALS against NaN/garbage but left CONTEXT values able to
    crash scoring (a non-numeric `age_months` raised TypeError) or subtly skew it
    (an out-of-range `previous_o2`, e.g. 200%, influenced the score). This
    sanitizes context at the same boundary as validate_vitals:
      - scalar numeric keys: dropped if non-numeric, bool, non-finite, OR outside
        their physical range
      - list numeric keys: out-of-range / non-finite elements filtered out
    A dropped value makes the engine treat that signal as absent, which it
    already handles, rather than crashing or trusting garbage.
    """
    # WHAT IS PHYSICALLY IMPOSSIBLE IS DOMAIN KNOWLEDGE. The tables default
    # to the pediatric ones so every existing caller is unchanged, but the
    # engine now passes its cassette's. A plant's rpm and a child's heart
    # rate have nothing to say to each other.
    if scalar_bounds is None:
        scalar_bounds = _NUMERIC_CONTEXT_SCALAR_BOUNDS
    if list_bounds is None:
        list_bounds = _NUMERIC_CONTEXT_LIST_BOUNDS
    if not isinstance(context, dict):
        return {}, [f"context was {type(context).__name__}, not a dict; replaced with empty"]

    cleaned: Dict[str, Any] = {}
    notes: List[str] = []
    for key, val in context.items():
        if key in scalar_bounds:
            if not _finite_number(val):
                notes.append(f"dropped non-numeric context['{key}']={val!r}")
                continue
            bounds = scalar_bounds[key]
            if bounds is not None and not (bounds[0] <= val <= bounds[1]):
                notes.append(f"dropped out-of-range context['{key}']={val} (bounds {bounds})")
                continue
            cleaned[key] = val
        elif key in list_bounds:
            if not isinstance(val, (list, tuple)):
                notes.append(f"dropped non-list context['{key}']={val!r}")
                continue
            bounds = list_bounds[key]
            good = [
                x for x in val
                if _finite_number(x) and (bounds is None or bounds[0] <= x <= bounds[1])
            ]
            if len(good) != len(val):
                notes.append(f"filtered {len(val) - len(good)} bad element(s) from context['{key}']")
            cleaned[key] = good
        else:
            # Non-numeric context keys (e.g. 'alert' strings) pass through unchanged.
            cleaned[key] = val
    return cleaned, notes


# ============================================================================
# PARAMETER-SET PROVENANCE (ported from OBSERVE, finding I-3)
# ============================================================================
# Two builds with different calibration constants could produce byte-identical
# audit records on identical inputs, so a verdict was not independently
# replayable and drift in a threshold was invisible downstream. PARAMETER_SET
# is the declared manifest of the core's calibration surface; its SHA-256,
# PARAMETER_SET_VERSION, is stamped on every FusedVerdict and folded into the
# fingerprinted decision payload and the audit entry. test_observe_invariants.py
# asserts each entry still tracks its live constant.
#
# Scope. Covered: the module constants named here, which the engine uses with
# no override (EscalationPolicy is built with the declared dwell and lock).
# Not covered: the score increments inside the adapters and the branch logic
# of evaluate, EscalationPolicy and regime_distribution; those are attested by
# the source revision that produced the build. The cassette's own calibration
# (engine selection, hard-rule threshold) is bound through the cassette name
# and version recorded in the same decision payload, not through this hash.
#
# Label history. v1 named two different parameter sets: this core's, and OBSERVE's
# own engine (which also declared heavy_path_entropy_trigger and
# heuristic_hard_rule_threshold, and lacked unassessable_confidence_penalty).
# This core is v2 so the same label never names different content.
#
# copy.deepcopy so this is a snapshot taken at import, not a live alias of the
# module dicts: a runtime mutation of PEDIATRIC_NORMS would otherwise shift the
# effective config while the version stamp stayed byte-identical.
PARAMETER_SET: Dict[str, Any] = copy.deepcopy({
    "schema": "observe.parameters/v2",
    "pediatric_norms": PEDIATRIC_NORMS,
    "drift_sigma_threshold": DRIFT_SIGMA_THRESHOLD,
    "vitals_physical_bounds": {k: list(v) for k, v in VITALS_PHYSICAL_BOUNDS.items()},
    "regime_distribution_bands": [[lb, shape] for lb, shape in REGIME_DISTRIBUTION_BANDS],
    "regime_critical_floor_default": REGIME_CRITICAL_FLOOR_DEFAULT,
    "drift_critical_floor": DRIFT_CRITICAL_FLOOR,
    "escalation_dwell_threshold": ESCALATION_DWELL_THRESHOLD,
    "escalation_lock_seconds": ESCALATION_LOCK_SECONDS,
    "regime_risk_floor": REGIME_RISK_FLOOR,
    "unassessable_confidence_penalty": UNASSESSABLE_CONFIDENCE_PENALTY,
})


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


PARAMETER_SET_VERSION: str = hashlib.sha256(_canonical_json(PARAMETER_SET).encode("utf-8")).hexdigest()


def verdict_state(subject: str, decision_fingerprint: str) -> Dict[str, Any]:
    """The state one verdict commits to, chained per subject by predecessor.

    The fingerprint already covers the observation, the engine outputs, the
    verdict, the parameter-set version and the cassette identity, so the
    commitment binds only the subject and the fingerprint. A verifier
    recomputes it from the audit entry with
    governance_contracts.compute_state_commitment(predecessor, verdict_state(...)).
    """
    return {"subject": subject, "decision_fingerprint": decision_fingerprint}


def decision_fingerprint(data: Dict[str, Any]) -> str:
    """Reproducible SHA256 of the decision-relevant payload (no wall-clock).

    Identical recorded inputs produce an identical fingerprint across processes and
    runs — this is the hash to use for forensic decision replay. It is deliberately
    separate from the ledger's chained immutable_hash, which also binds insertion
    time and chain position for tamper-evidence and is NOT reproducible across runs.
    """
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


#: The age groups, youngest first. (Until 2026-11-23 the last three were one group, "child", 3 to 18 years.)
AGE_GROUP_NAMES = ("neonatal", "infant", "toddler", "preschool", "school", "adolescent")

#: Upper bounds, in months, of every group but the last (3 months, 1 year, 3 years, 6 years, 12 years); at or beyond the
#: last bound is "adolescent" (12 years up to the supported population's upper limit).
AGE_GROUP_UPPER_MONTHS = (3, 12, 36, 72, 144)


def get_age_group(age_months: Optional[int], bounds: Tuple[float, ...] = AGE_GROUP_UPPER_MONTHS) -> str:
    """Map age in months to clinical age group. Returns 'generic' if age unknown.

    `bounds` is the clinician-adjustable setting (see clinical_settings); the default is the table above."""
    if age_months is None:
        return "generic"
    for name, upper in zip(AGE_GROUP_NAMES, bounds):
        if age_months < upper:
            return name
    return AGE_GROUP_NAMES[-1]


def regime_distribution(risk_score: float, critical_floor: float = REGIME_CRITICAL_FLOOR_DEFAULT) -> Dict[str, float]:
    """
    Risk-stratified regime probability distribution.
    FIX: Replaces broken linear-scaling distributions (where 'critical' was
    capped artificially low even at risk_score=1.0). Now critical probability
    properly dominates at high risk. critical_floor ensures critical never
    truly hits zero (residual clinical uncertainty).
    """
    # A fresh dict per call: the floor adjustment below mutates it.
    d = dict(REGIME_DISTRIBUTION_BANDS[-1][1])
    for lower_bound, shape in REGIME_DISTRIBUTION_BANDS:
        if risk_score >= lower_bound:
            d = dict(shape)
            break

    if d["critical"] < critical_floor:
        deficit = critical_floor - d["critical"]
        d["critical"] = critical_floor
        d["stable"] = max(0.0, d["stable"] - deficit)

    return d

# ============================================================================
# RISK ASSESSMENT ADAPTERS (all 6 engines, with session fixes applied)
# ============================================================================

class RiskAdapters:
    """All 6 risk assessment engines, consolidated with fixes from code review."""

    @staticmethod
    def heuristic(vitals: VitalsSnapshot, norms: Optional[Mapping[str, Mapping[str, float]]] = None,
                  age_bounds: Tuple[float, ...] = AGE_GROUP_UPPER_MONTHS,
                  critical_o2_below: float = 88.0, hypothermia_below: float = 35.0) -> RiskOutput:
        """FIX: confidence = data-completeness, not history_quality formula. Age-adjusted norms.

        The keyword arguments are the clinician-adjustable settings (clinical_settings.ClinicalSettings); every
        default is the value this function always used."""
        triggered = []
        score = 0.0

        age_months = vitals.context.get("age_months")
        has_history = "previous_o2" in vitals.context and "previous_hr" in vitals.context

        if age_months is None:
            logger.warning(f"HEURISTIC: age_months missing for {patient_tag(vitals.patient_id)}; using generic norms")

        age_group = get_age_group(age_months, age_bounds)
        thresh = (PEDIATRIC_NORMS if norms is None else norms)[age_group]

        if vitals.oxygen_saturation < critical_o2_below:
            triggered.append(f"CRITICAL_O2: {vitals.oxygen_saturation}% (<{critical_o2_below:g}%)")
            score += 0.5
        elif vitals.oxygen_saturation < thresh["o2_low"]:
            triggered.append(f"WARNING_O2: {vitals.oxygen_saturation}% (<{thresh['o2_low']}%)")
            score += 0.2

        if vitals.heart_rate > thresh["hr_high"]:
            triggered.append(f"TACHYCARDIA: {vitals.heart_rate} > {thresh['hr_high']}")
            score += 0.2
        elif vitals.heart_rate < thresh["hr_low"]:
            triggered.append(f"BRADYCARDIA: {vitals.heart_rate} < {thresh['hr_low']}")
            score += 0.3

        if vitals.respiratory_rate > thresh["rr_high"]:
            triggered.append(f"TACHYPNEA: {vitals.respiratory_rate} > {thresh['rr_high']}")
            score += 0.15

        if vitals.temperature > thresh["temp_high"]:
            triggered.append(f"FEVER: {vitals.temperature}°C > {thresh['temp_high']}°C")
            score += 0.1
        elif vitals.temperature < hypothermia_below:
            line = f"{hypothermia_below:.1f}" if round(hypothermia_below, 1) == hypothermia_below else f"{hypothermia_below:g}"
            triggered.append(f"HYPOTHERMIA: {vitals.temperature}°C < {line}°C")
            score += 0.4

        score = min(score, 1.0)

        if age_months is not None and has_history:
            confidence = 0.95
        elif age_months is not None:
            confidence = 0.85
        else:
            confidence = 0.70

        return RiskOutput("heuristic", score, confidence, regime_distribution(score), triggered, datetime.now(timezone.utc))

    @staticmethod
    def zscore_deviation(vitals: VitalsSnapshot, norms: Optional[Mapping[str, Mapping[str, float]]] = None,
                         age_bounds: Tuple[float, ...] = AGE_GROUP_UPPER_MONTHS) -> RiskOutput:
        """Z-score deviation from age-band norms for SpO2 and heart rate (formerly named `bayesian`).

        This is not Bayesian inference: there is no prior, no likelihood and no posterior. Each z-score is measured against
        a centre taken from the age group's norms (spread: 3.0 for SpO2, a quarter of the norm range for heart rate) and
        becomes a deviation weight `1 - exp(-k * z**2)`, with k 0.15 for SpO2 (below the centre only) and 0.10 for heart
        rate (the `likelihood_*` locals hold these weights, not likelihoods). When SpO2 is more than 2 SD below its
        centre, 0.4 times its weight is added; when heart rate is more than 2 SD from its centre, 0.3 times its weight is
        added. Confidence is the constant 0.85, not a prior. The engine key stays "bayesian" (in
        `ObserveClinicalEngine.ENGINE_MAP`, in `RiskOutput.engine_name` and in every recorded decision), and
        `RiskAdapters.bayesian` stays as an alias, so no caller or stored record breaks.

        `norms` and `age_bounds` are the clinician-adjustable settings; the defaults are the original tables."""
        triggered = []
        debug_info = {}

        age_months = vitals.context.get("age_months")
        age_group = get_age_group(age_months, age_bounds)
        thresh = (PEDIATRIC_NORMS if norms is None else norms)[age_group]

        o2_mean, o2_std = (thresh["o2_low"] + 100) / 2.0, 3.0
        hr_mean, hr_std = (thresh["hr_high"] + thresh["hr_low"]) / 2.0, (thresh["hr_high"] - thresh["hr_low"]) / 4.0

        z_o2 = (vitals.oxygen_saturation - o2_mean) / o2_std
        z_hr = (vitals.heart_rate - hr_mean) / hr_std

        debug_info["z_o2"] = round(z_o2, 3)
        debug_info["z_hr"] = round(z_hr, 3)

        # FIX: continuous sigmoid-like likelihood instead of step-function cliff
        likelihood_critical = 1.0 - math.exp(-0.15 * (max(0, -z_o2)) ** 2)
        # FIX: deviation-increasing warning likelihood (was max(z,3) which capped large z)
        likelihood_warning = 1.0 - math.exp(-0.10 * (z_hr ** 2))

        score = 0.0
        if z_o2 < -2.0:
            triggered.append(f"O2_DEVIATION: {vitals.oxygen_saturation}% is {abs(z_o2):.1f}SD below expected")
            score += 0.4 * likelihood_critical

        if abs(z_hr) > 2.0:
            triggered.append(f"HR_DEVIATION: {vitals.heart_rate}bpm is {abs(z_hr):.1f}SD from expected")
            score += 0.3 * likelihood_warning

        score = min(score, 1.0)

        # NOTE: confidence floor reflects prior strength, not necessarily evidence strength.
        # A confident "stable" verdict with no abnormal z-scores still carries 0.85 confidence
        # because absence-of-deviation is itself informative under this model.
        confidence = 0.85

        out = RiskOutput("bayesian", score, confidence, regime_distribution(score), triggered, datetime.now(timezone.utc))
        out.debug_info = debug_info  # FIX: diagnostics go here, not triggered_rules
        return out

    # Backward-compatible alias: the old, misleading name. Same function; see `zscore_deviation`.
    bayesian = zscore_deviation

    @staticmethod
    def trajectory(vitals: VitalsSnapshot) -> RiskOutput:
        """FIX: per-minute units, initialize all momentum vars, proper regime distribution,
        early-return on insufficient history with LOW (not medium) confidence."""
        previous_o2 = vitals.context.get("previous_o2")
        previous_hr = vitals.context.get("previous_hr")
        previous_rr = vitals.context.get("previous_rr")
        previous_temp = vitals.context.get("previous_temp")
        time_delta = vitals.context.get("time_delta_seconds", 60)

        if time_delta <= 0 or (previous_o2 is None and previous_hr is None and previous_rr is None):
            return RiskOutput(
                "trajectory", 0.0, 0.2, {"stable": 1.0, "caution": 0.0, "warning": 0.0, "critical": 0.0},
                ["Insufficient history for momentum analysis"], datetime.now(timezone.utc),
                abstained=True,
            )

        # FIX: initialize ALL momentum vars before conditional use (prevents NameError)
        o2_momentum = hr_momentum = rr_momentum = temp_momentum = None
        triggered = []
        score = 0.0
        dt_min = time_delta / 60.0  # FIX: per-minute, not per-second

        if previous_o2 is not None:
            o2_momentum = (vitals.oxygen_saturation - previous_o2) / dt_min
            if o2_momentum < -3.0:  # FIX: 3%/min (was unrealistic 0.5%/sec)
                triggered.append(f"O2_MOMENTUM: {o2_momentum:.2f}%/min drop")
                score += 0.4

        if previous_hr is not None:
            hr_momentum = (vitals.heart_rate - previous_hr) / dt_min
            if hr_momentum > 20.0:  # FIX: 20bpm/min (was unrealistic 2bpm/sec)
                triggered.append(f"HR_MOMENTUM: +{hr_momentum:.2f}bpm/min")
                score += 0.3
            if hr_momentum < -30.0:
                triggered.append(f"HR_DECELERATION: {hr_momentum:.2f}bpm/min")
                score += 0.4

        if previous_rr is not None:
            rr_momentum = (vitals.respiratory_rate - previous_rr) / dt_min
            if rr_momentum > 5.0:  # FIX: 5/min (was unrealistic 1/sec)
                triggered.append(f"RR_MOMENTUM: +{rr_momentum:.2f}/min")
                score += 0.25

        if previous_temp is not None:
            temp_momentum = (vitals.temperature - previous_temp) / dt_min
            if temp_momentum < -1.0:
                triggered.append(f"TEMP_DROP: {temp_momentum:.3f}°C/min")
                score += 0.3

        # FIX: bad_trends excludes temp (documented — temp moves slowly); no NameError risk
        bad_trends = sum([
            o2_momentum is not None and o2_momentum < -3.0,
            hr_momentum is not None and hr_momentum > 20.0,
            rr_momentum is not None and rr_momentum > 5.0,
        ])
        if bad_trends >= 2:
            triggered.append(f"MULTI_TREND_DETERIORATION: {bad_trends} vitals worsening simultaneously")
            score += 0.2

        score = min(score, 1.0)

        history_quality = sum(x is not None for x in [previous_o2, previous_hr, previous_rr, previous_temp]) / 4.0
        confidence = 0.6 + (0.3 * history_quality)

        return RiskOutput("trajectory", score, confidence, regime_distribution(score), triggered, datetime.now(timezone.utc))

    @staticmethod
    def drift(vitals: VitalsSnapshot) -> RiskOutput:
        """FIX: None-safe early exit (not falsy-0.0 check), documented critical floor."""
        baseline_o2 = vitals.context.get("baseline_o2")
        baseline_hr = vitals.context.get("baseline_hr")
        history_o2 = vitals.context.get("history_o2", [])
        history_hr = vitals.context.get("history_hr", [])

        # FIX: proper None guards — a baseline of 0.0 previously short-circuited incorrectly
        has_baseline = any(v is not None for v in [baseline_o2, baseline_hr])
        has_history = len(history_o2) >= 5 or len(history_hr) >= 5

        if not has_baseline or not has_history:
            return RiskOutput(
                "drift", 0.0, 0.3, {"stable": 1.0, "caution": 0.0, "warning": 0.0, "critical": 0.0},
                ["Insufficient history for drift detection"], datetime.now(timezone.utc),
                abstained=True,
            )

        triggered = []
        score = 0.0

        if baseline_o2 is not None and len(history_o2) >= 5:
            mean_o2 = sum(history_o2) / len(history_o2)
            var_o2 = sum((x - mean_o2) ** 2 for x in history_o2) / len(history_o2)
            std_o2 = math.sqrt(var_o2)
            z = abs(baseline_o2 - mean_o2) / std_o2 if std_o2 > 0 else 0
            if z > DRIFT_SIGMA_THRESHOLD:
                triggered.append(f"O2_DRIFT: baseline {baseline_o2}% is {z:.2f}SD from mean {mean_o2:.1f}%")
                score += 0.3

        if baseline_hr is not None and len(history_hr) >= 5:
            mean_hr = sum(history_hr) / len(history_hr)
            var_hr = sum((x - mean_hr) ** 2 for x in history_hr) / len(history_hr)
            std_hr = math.sqrt(var_hr)
            z = abs(baseline_hr - mean_hr) / std_hr if std_hr > 0 else 0
            if z > DRIFT_SIGMA_THRESHOLD:
                triggered.append(f"HR_DRIFT: baseline {baseline_hr} is {z:.2f}SD from mean {mean_hr:.0f}")
                score += 0.25

        score = min(score, 1.0)
        max_hist = max(len(history_o2), len(history_hr))
        confidence = 0.95 if max_hist >= 100 else 0.85 if max_hist >= 50 else 0.70 if max_hist >= 10 else 0.50

        # FIX: explicit DRIFT_CRITICAL_FLOOR documented: drift never reduces critical risk to exactly 0
        return RiskOutput("drift", score, confidence, regime_distribution(score, critical_floor=DRIFT_CRITICAL_FLOOR), triggered, datetime.now(timezone.utc))

    @staticmethod
    def behavioral_vaccine(vitals: VitalsSnapshot) -> RiskOutput:
        """FIX: independent dangerous-pattern detection (not elif chain),
        alert=None excluded (was default=True), base risk computed internally."""
        triggered = []

        # FIX: base risk computed independently — not dependent on upstream context
        score = 0.0
        if vitals.oxygen_saturation < 90.0:
            score += 0.4
        elif vitals.oxygen_saturation < 92.0:
            score += 0.2
        # Age-aware (was a flat >150 / <80, which flagged a healthy school-age child at 78 and a healthy infant at 155).
        hr_norms = PEDIATRIC_NORMS[get_age_group(vitals.context.get("age_months"))]
        if vitals.heart_rate > hr_norms["hr_high"] or vitals.heart_rate < hr_norms["hr_low"]:
            score += 0.3
        initial_risk = min(score, 1.0)
        triggered.append(f"BASE_RISK: {initial_risk:.2f}")

        # FIX: dangerous patterns checked INDEPENDENTLY (all can fire, not elif)
        dangerous_fired = []

        if (vitals.oxygen_saturation < 92.0 and vitals.heart_rate > 140
                and vitals.respiratory_rate > 35 and vitals.temperature > 38.5):
            dangerous_fired.append("SEPTIC_SHOCK")
            triggered.append("DANGEROUS_PATTERN: septic_shock (O2low+HRhigh+RRhigh+fever)")
            score += 0.40

        if vitals.oxygen_saturation < 90.0 and vitals.respiratory_rate > 45:
            dangerous_fired.append("RESPIRATORY_DISTRESS")
            triggered.append("DANGEROUS_PATTERN: respiratory_distress (O2<90 + RR>45)")
            score += 0.35

        if vitals.heart_rate > 150 and vitals.oxygen_saturation < 88.0:
            dangerous_fired.append("HYPOVOLEMIC_SHOCK")
            triggered.append("DANGEROUS_PATTERN: hypovolemic_shock (HR>150 + O2<88)")
            score += 0.35

        # FIX: alert default is None (was True) — benign reductions only apply when
        # no dangerous pattern fired AND alert context is explicitly known
        alert_status = vitals.context.get("alert")  # None if unknown

        if not dangerous_fired:
            if alert_status is not None:
                if vitals.temperature > 38.5 and vitals.heart_rate > 130 and vitals.respiratory_rate > 28:
                    triggered.append("BENIGN_PATTERN: fever_response")
                    score = max(score - 0.15, initial_risk * 0.5)
                if alert_status == "crying" and vitals.heart_rate > 140:
                    triggered.append("BENIGN_PATTERN: crying_baby")
                    score = max(score - 0.10, initial_risk * 0.5)
        else:
            triggered.append(f"DANGEROUS_PATTERNS_ACTIVE: suppressed benign reductions ({len(dangerous_fired)} signs)")

        score = max(0.0, min(score, 1.0))

        # FIX: confidence depends on whether alert context is known
        confidence = 0.90 if alert_status is not None else 0.75

        return RiskOutput("behavioral", score, confidence, regime_distribution(score), triggered, datetime.now(timezone.utc))

    @staticmethod
    def adversarial(vitals: VitalsSnapshot) -> RiskOutput:
        """FIX: streak detection (not single-pair), proper variance over real window,
        time-aware rate thresholds, float-safe comparison, no stable-floor special case.
        NOTE: low-O2+low-HR is CLINICAL (handled elsewhere), not flagged as adversarial."""
        triggered = []
        score = 0.0

        # FIX: streak detection — require 5+ identical consecutive readings, not a single pair
        recent_readings = vitals.context.get("recent_o2_readings", [])
        if len(recent_readings) >= 5:
            last_five = recent_readings[-5:]
            if len(set(last_five)) == 1:
                triggered.append(f"CONSTANT_VALUE_STREAK: {len(last_five)} identical O2 readings ({last_five[0]}%)")
                score += 0.3

        # FIX: proper variance over last-10 window (was a broken single-pair formula)
        if len(recent_readings) >= 10:
            window = recent_readings[-10:]
            mean = sum(window) / len(window)
            variance = sum((x - mean) ** 2 for x in window) / len(window)
            if variance < 0.01 and len(set(window)) > 1:
                triggered.append(f"LOW_VARIANCE_SENSOR: variance={variance:.4f} over 10 readings")
                score += 0.15

        if vitals.oxygen_saturation > 100.0 or vitals.oxygen_saturation < 0.0:
            triggered.append(f"OUT_OF_RANGE_O2: {vitals.oxygen_saturation}%")
            score += 0.3

        # FIX: time-aware percentage-change threshold (was ignoring time delta entirely)
        prev_o2 = vitals.context.get("previous_o2")
        time_delta = vitals.context.get("time_delta_seconds", 60)
        if prev_o2 is not None and time_delta > 0:
            pct_change_per_min = abs(vitals.oxygen_saturation - prev_o2) / (time_delta / 60.0)
            if pct_change_per_min > 15.0:  # >15%/min exceeds physiological plausibility
                triggered.append(f"IMPLAUSIBLE_RATE: {pct_change_per_min:.1f}%/min exceeds physiological limits")
                score += 0.25

        # NOTE: FIX — low O2 + low HR is a CLINICAL DANGER SIGN (e.g. pre-arrest
        # bradycardia + hypoxia), NOT an adversarial/sensor-fault pattern. Deliberately
        # NOT flagged here; handled by heuristic/behavioral adapters.

        score = min(score, 1.0)

        # FIX: float-safe comparison (was `risk_score == 0.0`)
        if score < 0.01:
            regimes = {"stable": 1.0, "caution": 0.0, "warning": 0.0, "critical": 0.0}
        else:
            # FIX: no special-cased "stable floor" — same distribution as other adapters
            regimes = regime_distribution(score)

        return RiskOutput("adversarial", score, 0.70, regimes, triggered, datetime.now(timezone.utc))


# ============================================================================
# PHYSIOLOGICAL TELEMETRY DETECTION (gating for advanced adapter)
# ============================================================================

# These are the "rich" physiological signals the physiological_reserve adapter
# consumes. None come from a basic bedside monitor — they require NIRS perfusion,
# continuous lactate, HRV-derived autonomic tone, etc. The adapter only contributes
# risk from axes whose telemetry is ACTUALLY present (see _PHYSIO_AXIS_KEYS).
_PHYSIO_AXIS_KEYS = {
    "topology": ["organ_coupling_index", "organ_failures"],
    "capacity": ["perfusion_index", "metabolic_load_index", "oxygen_demand_index"],
    "resource": ["reserve_index", "substrate_level", "tissue_viability", "energy_ratio"],
    "integrity": ["integrity_events", "critical_integrity_events", "infection_burden_index"],
    "phase": ["phase", "compensation_index", "decomp_index"],
}


def _has_physiological_telemetry(vitals: "VitalsSnapshot") -> bool:
    """True if ANY rich physiological axis has at least one real input present."""
    ctx = vitals.context
    for keys in _PHYSIO_AXIS_KEYS.values():
        if any(k in ctx for k in keys):
            return True
    return False


class RiskAdaptersPhysiological:
    """
    Advanced physiological-reserve adapter (the 7th engine).

    Adapted from a six-axis systems-physiology decomposition. Two critical
    departures from the original prototype that make it safe to fuse:

    1. AXIS GATING: each of the six axes (topology, capacity, resource,
       integrity, phase, instability) only contributes risk if its telemetry
       is ACTUALLY present in context. Absent axes contribute nothing and do
       NOT dilute the score toward a false "all systems perfect" reading.
       (The prototype defaulted every missing input to perfect health, which
       made five of six axes permanently inert and pinned future_harm ~0.)

    2. CALIBRATED REGIME MAPPING: risk_score is piped through the platform's
       shared regime_distribution() — NOT a bespoke softmax. The prototype's
       softmax over near-constant scores produced a ~uniform distribution that
       rated a critically hypoxic child at 38% "stable" / 20% "critical",
       barely distinguishable from a healthy baby. regime_distribution() makes
       a high risk_score actually map to a critical-dominant distribution.

    instability (HR-variability over the recent window) is the one axis built
    on data a standard monitor already provides, so it always contributes when
    hr_history is present, regardless of the rich-telemetry axes.
    """

    @staticmethod
    def _topology_risk(ctx: Dict[str, Any]) -> Optional[float]:
        if not any(k in ctx for k in _PHYSIO_AXIS_KEYS["topology"]):
            return None
        coupling = ctx.get("organ_coupling_index", 1.0)
        failures = ctx.get("organ_failures", 0)
        total = ctx.get("total_organs", 6)
        coupling_risk = max(0.0, min(1.0, 1.0 - coupling))
        loss_risk = max(0.0, min(1.0, failures / max(total, 1)))
        return max(0.0, min(1.0, 0.6 * coupling_risk + 0.4 * loss_risk))

    @staticmethod
    def _capacity_risk(ctx: Dict[str, Any]) -> Optional[float]:
        if not any(k in ctx for k in _PHYSIO_AXIS_KEYS["capacity"]):
            return None
        perfusion = ctx.get("perfusion_index", 1.0)
        load = ctx.get("metabolic_load_index", 1.0)
        demand = ctx.get("oxygen_demand_index", 1.0)
        reserve_risk = 1.0 if load <= 0 else max(0.0, min(1.0, 1.0 - perfusion / load))
        imbalance_risk = 1.0 if demand <= 0 else max(0.0, min(1.0, abs(perfusion - demand) / demand))
        return max(0.0, min(1.0, 0.6 * reserve_risk + 0.4 * imbalance_risk))

    @staticmethod
    def _resource_risk(ctx: Dict[str, Any]) -> Optional[float]:
        if not any(k in ctx for k in _PHYSIO_AXIS_KEYS["resource"]):
            return None
        reserve = ctx.get("reserve_index", 1.0)
        substrate = ctx.get("substrate_level", 1.0)
        viability = ctx.get("tissue_viability", 1.0)
        energy = ctx.get("energy_ratio", 1.0)
        reserve_risk = max(0.0, min(1.0, 1.0 - reserve))
        bio = max(0.0, min(1.0, 0.4 * (1 - substrate) + 0.3 * (1 - viability) + 0.3 * (1 - energy)))
        return max(0.0, min(1.0, 0.5 * reserve_risk + 0.5 * bio))

    @staticmethod
    def _integrity_risk(ctx: Dict[str, Any]) -> Optional[float]:
        if not any(k in ctx for k in _PHYSIO_AXIS_KEYS["integrity"]):
            return None
        events = ctx.get("integrity_events", 0.0)
        critical = ctx.get("critical_integrity_events", 0.0)
        infection = ctx.get("infection_burden_index", 0.0)
        event_risk = max(0.0, min(1.0, 0.10 * events + 0.30 * critical))
        return max(0.0, min(1.0, 0.6 * event_risk + 0.4 * max(0.0, min(1.0, infection))))

    @staticmethod
    def _phase_risk(ctx: Dict[str, Any]) -> Optional[float]:
        if not any(k in ctx for k in _PHYSIO_AXIS_KEYS["phase"]):
            return None
        phase = ctx.get("phase", "stable") or "stable"
        base = {"stable": 0.1, "compensation": 0.3, "decompensation": 0.6, "collapse": 0.9}.get(phase, 0.3)
        comp = max(0.0, min(1.0, ctx.get("compensation_index", 0.0)))
        decomp = max(0.0, min(1.0, ctx.get("decomp_index", 0.0)))
        return max(0.0, min(1.0, base + 0.3 * decomp - 0.2 * comp))

    @staticmethod
    def _instability_risk(ctx: Dict[str, Any]) -> Optional[float]:
        history = ctx.get("hr_history", [])
        if len(history) < 3:
            return None
        diffs = [abs(history[i] - history[i - 1]) for i in range(1, len(history))]
        mean_diff = sum(diffs) / len(diffs)
        return max(0.0, min(1.0, mean_diff / 30.0))

    @staticmethod
    def physiological_reserve(vitals: "VitalsSnapshot") -> "RiskOutput":
        ctx = vitals.context
        triggered = []
        debug_info = {}

        # Compute each axis; None => telemetry absent => axis excluded from the mean
        axes = {
            "topology": RiskAdaptersPhysiological._topology_risk(ctx),
            "capacity": RiskAdaptersPhysiological._capacity_risk(ctx),
            "resource": RiskAdaptersPhysiological._resource_risk(ctx),
            "integrity": RiskAdaptersPhysiological._integrity_risk(ctx),
            "phase": RiskAdaptersPhysiological._phase_risk(ctx),
            "instability": RiskAdaptersPhysiological._instability_risk(ctx),
        }

        present = {k: v for k, v in axes.items() if v is not None}
        debug_info["axes_present"] = list(present.keys())
        debug_info["axes_values"] = {k: round(v, 3) for k, v in present.items()}

        if not present:
            # No rich telemetry at all — adapter abstains with LOW confidence so it
            # does not skew fusion. (Critically: it does NOT emit a confident "stable".)
            return RiskOutput(
                "physiological_reserve", 0.0, 0.2,
                {"stable": 1.0, "caution": 0.0, "warning": 0.0, "critical": 0.0},
                ["No rich physiological telemetry available; adapter abstains"],
                datetime.now(timezone.utc), debug_info,
                abstained=True,
            )

        # Risk = mean of PRESENT axes only (absent axes neither help nor hurt)
        risk_score = sum(present.values()) / len(present)
        risk_score = max(0.0, min(1.0, risk_score))

        for name, val in present.items():
            if val >= 0.5:
                triggered.append(f"PHYSIO_{name.upper()}: risk={val:.2f} (axis elevated)")

        # Confidence scales with how many axes we could actually measure:
        # 1 axis -> 0.45, 6 axes -> 0.95. More instrumentation => more trustworthy.
        confidence = 0.45 + 0.50 * (len(present) / 6.0)

        return RiskOutput(
            "physiological_reserve", risk_score, confidence,
            regime_distribution(risk_score),  # CALIBRATED — shared platform mapping
            triggered or [f"Physiological reserve assessed across {len(present)} axes"],
            datetime.now(timezone.utc), debug_info,
        )


# ============================================================================
# CONFIDENCE-WEIGHTED FUSION (formerly named BayesianFusion)
# ============================================================================

class ConfidenceWeightedFusion:
    """Confidence-weighted fusion of multiple engine outputs (formerly named `BayesianFusion`).

    This is not Bayesian: no prior is updated and no posterior is computed. The fused risk and the regime distribution
    are averages of the active engines' outputs weighted by each engine's confidence (a linear opinion pool), with a
    syndrome floor: a DANGEROUS_PATTERN finding raises the fused risk to that engine's own score. `BayesianFusion`
    stays as an alias, so no caller breaks."""

    @staticmethod
    def fuse(outputs: List[RiskOutput]) -> tuple[float, float, Dict[str, float], str]:
        if not outputs:
            return 0.0, 0.0, {"stable": 1.0, "caution": 0.0, "warning": 0.0, "critical": 0.0}, "No outputs"

        # CRITICAL FIX: exclude abstaining engines from fusion entirely. An engine that
        # returns abstained=True is saying "I have no data to assess this patient" — which
        # is fundamentally different from "this patient looks stable." Previously, three
        # low-confidence abstentions (trajectory/drift/physiological with no telemetry) could
        # outvote a single high-confidence septic-shock detection via confidence-weighted
        # averaging, dragging a genuinely critical patient back to "stable." We now fuse only
        # over engines that actually assessed the patient. If ALL abstained, we fall back to
        # the full set (degenerate case) so we never divide by zero or return nothing.
        active = [o for o in outputs if not o.abstained]
        fusion_set = active if active else outputs
        abstained_names = [o.engine_name for o in outputs if o.abstained]

        total_conf = sum(o.confidence for o in fusion_set)
        fused_risk = sum(o.risk_score * o.confidence for o in fusion_set) / total_conf if total_conf > 0 else 0.0

        regime_probs = {r: 0.0 for r in ["stable", "caution", "warning", "critical"]}
        for out in fusion_set:
            for regime, prob in out.regime_classification.items():
                regime_probs[regime] += prob * out.confidence
        regime_probs = {k: v / total_conf for k, v in regime_probs.items()} if total_conf > 0 else regime_probs

        # True Shannon entropy
        entropy = -sum(p * math.log2(p) for p in regime_probs.values() if p > 0)

        # CLINICAL SYNDROME FLOOR: a confirmed dangerous pattern (septic shock,
        # respiratory distress, hypovolemic shock — emitted by the behavioral adapter
        # with a "DANGEROUS_PATTERN:" tag) is a named clinical syndrome, not a vote to
        # be averaged. If any active engine reports one, the fused risk takes the MAX of
        # (confidence-weighted average, that engine's own risk_score). This prevents a
        # high-risk syndrome detection from being diluted below its detected severity by
        # other engines that assess different axes. Mirrors the hard-rule bypass rationale.
        syndrome_floor = 0.0
        for o in fusion_set:
            if any("DANGEROUS_PATTERN:" in r for r in o.triggered_rules):
                syndrome_floor = max(syndrome_floor, o.risk_score)
        if syndrome_floor > fused_risk:
            rationale_floor = f"; syndrome floor raised risk {fused_risk:.2f}->{syndrome_floor:.2f}"
            fused_risk = syndrome_floor
            # Re-derive regime distribution from the floored risk so regime tracks risk
            regime_probs = regime_distribution(fused_risk)
            entropy = -sum(p * math.log2(p) for p in regime_probs.values() if p > 0)
        else:
            rationale_floor = ""

        names = ", ".join(o.engine_name for o in fusion_set)
        rationale = f"Fused {len(fusion_set)} active engines ({names})"
        if abstained_names:
            rationale += f"; {len(abstained_names)} abstained ({', '.join(abstained_names)})"
        rationale += rationale_floor
        return fused_risk, entropy, regime_probs, rationale


# Backward-compatible alias: the old, misleading name. Same class; see `ConfidenceWeightedFusion`.
BayesianFusion = ConfidenceWeightedFusion


# ============================================================================
# ESCALATION POLICY (hysteresis + dwell)
# ============================================================================

class EscalationPolicy:
    """Hysteresis + dwell logic to prevent regime thrashing."""

    def __init__(self, dwell_threshold: int = ESCALATION_DWELL_THRESHOLD,
                 lock_seconds: int = ESCALATION_LOCK_SECONDS):
        self.dwell_threshold = dwell_threshold
        self.lock_seconds = lock_seconds
        self.current_regime = OperationalRegime.STABLE
        self.pending_regime: Optional[OperationalRegime] = None
        self.dwell_count = 0
        self.escalation_locked = False
        self.last_escalation_time: Optional[datetime] = None

    def evaluate(self, new_regime: OperationalRegime, timestamp: datetime) -> tuple[OperationalRegime, bool]:
        if self.escalation_locked and self.last_escalation_time:
            elapsed = (timestamp - self.last_escalation_time).total_seconds()
            if elapsed < self.lock_seconds:
                # The cooldown exists to stop a storm of repeats at the SAME severity. It must never
                # hide a genuine severity increase: a patient escalated at WARNING who worsens to
                # CRITICAL is a new event, and used to be held at WARNING until the lock expired and
                # two more readings confirmed.
                if _REGIME_SEVERITY[new_regime] <= _REGIME_SEVERITY[self.current_regime]:
                    return self.current_regime, False
            else:
                self.escalation_locked = False

        # A patient who is ALREADY escalated (WARNING) and whose candidate is higher is acted on at the first
        # reading, with no dwell (owner decision, PR-3): dwell damps noise at the edge of a first escalation,
        # and a worsening patient the system has already flagged is not that. A first escalation from STABLE or
        # CAUTION still needs its dwell, exactly as before.
        if (_REGIME_SEVERITY[self.current_regime] >= _REGIME_SEVERITY[OperationalRegime.WARNING]
                and _REGIME_SEVERITY[new_regime] > _REGIME_SEVERITY[self.current_regime]):
            self.current_regime = new_regime
            self.pending_regime = None
            self.dwell_count = 0
            self.escalation_locked = True
            self.last_escalation_time = timestamp
            return new_regime, True

        if new_regime == self.current_regime:
            self.pending_regime = None
            self.dwell_count = 0
            return self.current_regime, False

        # FIX: proper dwell accumulation — increments when the SAME new regime
        # is observed across consecutive calls (was reset incorrectly before)
        if new_regime == self.pending_regime:
            self.dwell_count += 1
        else:
            self.pending_regime = new_regime
            self.dwell_count = 1

        if self.dwell_count >= self.dwell_threshold:
            # An escalation is any move UP into WARNING or CRITICAL, including WARNING to CRITICAL.
            escalation = (new_regime.value in ("warning", "critical")
                          and _REGIME_SEVERITY[new_regime] > _REGIME_SEVERITY[self.current_regime])
            self.current_regime = new_regime
            self.pending_regime = None
            self.dwell_count = 0
            if escalation:
                self.escalation_locked = True
                self.last_escalation_time = timestamp
            return new_regime, escalation

        return self.current_regime, False


# ============================================================================
# AUDIT LEDGER (SHA256 cryptographic chain)
# ============================================================================

class LedgerArchiveError(ValueError):
    """The archive a bounded ledger was asked to continue is damaged, so it will not be continued silently."""


class ImmutableAuditLedger:
    """OBSERVE's hash-chained audit ledger.

    By default it is in memory and grows with every reading, forever. `max_entries` bounds it: once the ledger holds more than
    `max_entries` plus a tenth, the OLDEST entries are appended to `archive_path` (owner-only, fsynced) and dropped from memory,
    and the chain continues across the boundary (`anchor_hash` is the hash just before the first retained entry). Nothing is ever
    dropped unwritten: a bounded ledger must be given an archive, and if the archive cannot be written the entries stay in memory,
    the failure is reported through `on_error`, and the ledger is unbounded until the archive works again (memory over a silent
    loss of the audit record). `verify_integrity()` checks the retained part from the anchor; `verify_integrity(full=True)` streams
    the archive from the start and checks everything. `iter_all()` yields archived then retained entries.

    Restarts: built over an archive that already holds entries, the ledger checks that archive from the first entry and CONTINUES its
    chain (a damaged archive is refused with `LedgerArchiveError`; a half-written last line, which only a crash mid-write leaves, is
    moved to `<archive>.torn` and reported in `recovered`). The entries that were still in memory when a process died are not in the
    archive: call `flush_to_archive()` on a clean shutdown to write them. One process owns an archive; two ledgers on one file are
    not supported."""

    def __init__(self, max_entries: Optional[int] = None, archive_path: Any = None, on_error: Optional[Callable[[Dict[str, Any]], None]] = None):
        if max_entries is not None:
            if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
                raise ValueError(f"max_entries must be a whole number of entries from 1, or None, not {max_entries!r}")
            if archive_path is None:
                raise ValueError("a bounded ledger needs an archive_path: entries that leave memory are written there, "
                                 "never dropped")
        self.entries: List[Dict[str, Any]] = []
        self.chain_head = "0" * 64
        self.anchor_hash = "0" * 64              # the chain hash just before the first retained entry
        self.archived_count = 0
        self.max_entries = max_entries
        self.archive_path = None if archive_path is None else os.fspath(archive_path)
        self._on_error = on_error
        self._lock = threading.RLock()
        self._archive_size = 0                   # bytes of the archive that are committed (written AND fsynced)
        self._written_through = 0                # leading retained entries already in the file past the committed size (an fsync failed)
        self.recovered: Optional[Dict[str, Any]] = None
        if self.max_entries is not None and os.path.lexists(self.archive_path):
            self._resume()

    @staticmethod
    def _digest(entry: Dict[str, Any]) -> str:
        """The chain hash of an entry. Hashed through a JSON round trip, so an entry hashes the same in memory and after it has been
        written to the archive and read back (a dict with integer keys, a tuple or a non-JSON value would not otherwise)."""
        return hashlib.sha256(ImmutableAuditLedger._line(entry).encode()).hexdigest()

    @staticmethod
    def _line(entry: Dict[str, Any]) -> str:
        """An entry as canonical JSON text (what is hashed and what is archived). The round trip first makes every key text, so
        data with mixed integer and text keys can be sorted and written instead of failing the archive forever."""
        return json.dumps(json.loads(json.dumps(entry, default=str)), sort_keys=True)

    def append(self, patient_id: str, action: str, data: Dict[str, Any]) -> str:
        with self._lock:
            entry = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "patient_id": patient_id,
                "action": action,
                "data": copy.deepcopy(data),
                "previous_hash": self.chain_head,
            }
            block_hash = self._digest(entry)
            entry["immutable_hash"] = block_hash
            self.entries.append(entry)
            self.chain_head = block_hash
            self._rotate()
            return block_hash

    def _report(self, event: Dict[str, Any]) -> None:
        if self._on_error is not None:
            try:
                self._on_error(event)
            except Exception:  # noqa: BLE001
                pass

    def _open_archive(self, flags: int, mode: int = 0o600):
        """The archive file, never through a symbolic link, and tightened to owner-only if it was ever looser."""
        fd = os.open(self.archive_path, flags | getattr(os, "O_NOFOLLOW", 0), mode)
        if flags & (os.O_WRONLY | os.O_RDWR):
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                pass
        return fd

    def _resume(self) -> None:
        """Continue the chain of an archive an earlier process wrote, after checking all of it."""
        expected, count, good = "0" * 64, 0, 0
        try:
            with os.fdopen(self._open_archive(os.O_RDONLY), "rb") as fh:
                for raw in fh:
                    if not raw.endswith(b"\n"):
                        break                      # a torn last line: a crash in the middle of a write
                    try:
                        entry = json.loads(raw)
                    except ValueError as exc:
                        raise LedgerArchiveError(f"archive entry {count + 1} is not valid JSON ({exc})") from None
                    if not isinstance(entry, dict) or not self._entry_ok(entry, expected):
                        raise LedgerArchiveError(f"archive entry {count + 1} breaks the hash chain; move the file aside and "
                                                 "investigate before starting")
                    expected, count, good = entry["immutable_hash"], count + 1, good + len(raw)
        except OSError as exc:
            raise LedgerArchiveError(f"the archive cannot be read ({type(exc).__name__}: {exc})") from None
        size = os.path.getsize(self.archive_path)
        if size > good:
            torn = self.archive_path + ".torn"
            try:
                with os.fdopen(self._open_archive(os.O_RDONLY), "rb") as src:
                    src.seek(good)
                    tail = src.read()
                with os.fdopen(os.open(torn, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600), "ab") as out:
                    out.write(tail)
                    out.flush()
                    os.fsync(out.fileno())
                fd = self._open_archive(os.O_WRONLY)
                try:
                    os.ftruncate(fd, good)
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError as exc:
                raise LedgerArchiveError(f"the archive ends in a half-written line and could not be repaired "
                                         f"({type(exc).__name__}: {exc})") from None
            self.recovered = {"kind": "ledger_archive_torn_tail", "torn_bytes": size - good, "kept_entries": count,
                              "saved_to": torn}
        self.chain_head = self.anchor_hash = expected
        self.archived_count = count
        self._archive_size = good

    def _rotate(self, everything: bool = False) -> None:
        if self.max_entries is None:
            return
        if not everything and len(self.entries) <= self.max_entries + max(1, self.max_entries // 10):
            return
        n = len(self.entries) if everything else len(self.entries) - self.max_entries
        if n <= 0:
            return
        batch = self.entries[:n]
        fh = None
        start = None
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.archive_path)), exist_ok=True)
            fh = os.fdopen(self._open_archive(os.O_WRONLY | os.O_CREAT | os.O_APPEND), "ab")
            start = os.fstat(fh.fileno()).st_size
            try:
                # Entries already in the file (written, then the fsync failed) are not written twice.
                fresh = batch[min(self._written_through, len(batch)):]
                fh.write("".join(self._line(e) + "\n" for e in fresh).encode("utf-8"))
                fh.flush()
            except Exception:
                try:
                    os.ftruncate(fh.fileno(), start)     # no half-written line, no entry left half in the file
                except OSError:
                    pass
                raise
            self._written_through = len(batch)
            os.fsync(fh.fileno())
            committed = os.fstat(fh.fileno()).st_size
        except Exception as exc:  # noqa: BLE001 - keep the entries in memory rather than lose them
            self._report({"kind": "ledger_archive_failed", "error": f"{type(exc).__name__}: {exc}", "retained": len(self.entries)})
            return
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
        self._archive_size = committed
        self._written_through = 0
        self.anchor_hash = batch[-1]["immutable_hash"]
        self.archived_count += len(batch)
        del self.entries[:len(batch)]

    def flush_to_archive(self) -> int:
        """Write every retained entry to the archive (a clean shutdown). Returns how many entries are archived in all; the retained
        ones stay in memory until it succeeds, and a failure is reported through `on_error` like any other."""
        with self._lock:
            self._rotate(everything=True)
            return self.archived_count

    def _read_archive(self, size: int):
        """The first `size` bytes of the archive as entries. `size` is a committed length taken under the lock, so a rotation that
        runs while this reads can only append beyond it."""
        with os.fdopen(self._open_archive(os.O_RDONLY), "rb") as fh:
            remaining = size
            while remaining > 0:
                line = fh.readline()
                if not line:
                    raise ValueError("the archive is shorter than the ledger says it is")
                remaining -= len(line)
                if remaining < 0:
                    raise ValueError("the archive's committed length does not end on an entry")
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    raise ValueError("an archive line is not an entry")
                yield entry

    def iter_all(self, retained_first: bool = False):
        """Archived entries (oldest first, from the archive file) then the retained ones; `retained_first` yields the retained
        ones first, so a search for something recent need not read the archive. One consistent snapshot, whatever rotates while it
        is read. Raises ValueError or OSError if the archive is unreadable or damaged."""
        with self._lock:
            retained = list(self.entries)
            size = self._archive_size
        return self._iter(retained, size, retained_first)

    def _iter(self, retained, size, retained_first):
        if retained_first:
            yield from retained
        if size:
            yield from self._read_archive(size)
        if not retained_first:
            yield from retained

    def _entry_ok(self, entry: Dict[str, Any], expected_prev: str) -> bool:
        if entry.get("previous_hash") != expected_prev:
            return False
        target = copy.deepcopy(entry)
        stored_hash = target.pop("immutable_hash", None)
        return stored_hash == self._digest(target)

    def verify_integrity(self, full: bool = False) -> bool:
        """Is the chain intact? The retained entries from the anchor by default; `full=True` also streams the archive from the
        first entry ever written, which can be slow on a long-running deployment."""
        try:
            with self._lock:
                if full:
                    expected_prev, entries = "0" * 64, self.iter_all()
                else:
                    expected_prev, entries = self.anchor_hash, list(self.entries)
            for entry in entries:
                if not self._entry_ok(entry, expected_prev):
                    return False
                expected_prev = entry["immutable_hash"]
            return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def query_patient(self, patient_id: str, include_archive: bool = False) -> List[Dict[str, Any]]:
        if include_archive:
            source = self.iter_all()
        else:
            with self._lock:
                source = list(self.entries)
        return [e for e in source if e["patient_id"] == patient_id]

    def export_json(self, include_archive: bool = False) -> str:
        if include_archive:
            entries = list(self.iter_all())
        else:
            with self._lock:
                entries = list(self.entries)
        return json.dumps(entries, indent=2, default=str)


# ============================================================================
# ASYNC SCHEDULER — FIX: retry-requeue, CancelledError re-raised,
#   finally-block guarantees, queue_size() instead of direct .queue access
# ============================================================================

class JobQueue:
    """FIX: queue initialized in constructor (no init-on-first-use race condition).
    FIX: bounded job storage — completed_jobs evicted FIFO past max_completed_history."""

    def __init__(self, max_completed_history: int = 1000):
        self.queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self.jobs: Dict[str, ScheduledJob] = {}
        self.completed_jobs: "OrderedDict[str, ScheduledJob]" = OrderedDict()
        self.max_completed_history = max_completed_history
        self._lock = asyncio.Lock()

    def _evict_old_completed(self) -> None:
        """FIX: prevent unbounded growth of jobs/completed_jobs over long runs."""
        while len(self.completed_jobs) > self.max_completed_history:
            old_job_id, _ = self.completed_jobs.popitem(last=False)
            self.jobs.pop(old_job_id, None)

    async def submit(self, patient_id: str, vitals: Dict[str, Any], priority: int = 2) -> str:
        async with self._lock:
            job = ScheduledJob(patient_id=patient_id, vitals_snapshot=vitals)
            self.jobs[job.job_id] = job
            await self.queue.put((priority, job.job_id))
            return job.job_id

    async def mark_failed_and_requeue(self, job_id: str, priority: int = 1) -> None:
        """FIX: mark_failed now actually re-enqueues (was a no-op before)."""
        async with self._lock:
            job = self.jobs.get(job_id)
            if not job:
                logger.warning(f"mark_failed: unknown job_id {job_id}")
                return
            if job.retry_count < job.max_retries:
                job.retry_count += 1
                job.status = JobStatus.QUEUED
                await self.queue.put((priority, job_id))
            else:
                job.status = JobStatus.FAILED
                self.completed_jobs[job_id] = job
                self._evict_old_completed()

    async def complete(self, job_id: str, result: Dict[str, Any]) -> None:
        async with self._lock:
            job = self.jobs.get(job_id)
            if not job:
                logger.warning(f"complete: unknown job_id {job_id}")
                return
            job.status = JobStatus.COMPLETED
            job.final_result = result
            self.completed_jobs[job_id] = job
            self._evict_old_completed()

    def queue_size(self) -> int:
        """FIX: safe accessor — external callers should never touch .queue directly."""
        return self.queue.qsize()

    def export_summary(self) -> Dict[str, Any]:
        """FIX: only primitive types returned — no raw datetime serialization issues."""
        return {
            "total_jobs": len(self.jobs),
            "completed": sum(1 for j in self.completed_jobs.values() if j.status == JobStatus.COMPLETED),
            "failed": sum(1 for j in self.completed_jobs.values() if j.status == JobStatus.FAILED),
            "queue_depth": self.queue_size(),
        }


class AsyncJobScheduler:
    """
    Prioritized async job execution.
    FIXES: CancelledError re-raised after task_done(); errors from gather()
    are inspected and logged (not swallowed).
    """

    def __init__(self, num_workers: int = 2):
        self.job_queue = JobQueue()
        self.num_workers = num_workers
        self.tasks: List[asyncio.Task] = []
        self.is_running = False

    async def start(self, execution_router: Callable[[Dict[str, Any]], Any]) -> None:
        self.is_running = True
        for i in range(self.num_workers):
            self.tasks.append(asyncio.create_task(self._worker_loop(i, execution_router)))

    async def submit_job(self, patient_id: str, vitals: Dict[str, Any], priority: int = 2) -> str:
        return await self.job_queue.submit(patient_id, vitals, priority)

    async def _worker_loop(self, worker_id: int, execution_router: Callable[[Dict[str, Any]], Any]) -> None:
        while self.is_running:
            try:
                priority, job_id = await self.job_queue.queue.get()
            except asyncio.CancelledError:
                raise  # FIX: re-raise so gather() sees cancellation, not silent stop

            try:
                async with self.job_queue._lock:
                    job = self.job_queue.jobs.get(job_id)
                    if not job:
                        continue
                    job.status = JobStatus.RUNNING

                try:
                    result = await execution_router(job.vitals_snapshot)
                    result_dict = asdict(result) if hasattr(result, "regime") else result
                    await self.job_queue.complete(job_id, result_dict)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"Worker-{worker_id} error on job {job_id}: {e}")
                    await self.job_queue.mark_failed_and_requeue(job_id)
            finally:
                # FIX: guaranteed task_done() regardless of success/failure/cancel
                self.job_queue.queue.task_done()

    async def stop(self) -> None:
        self.is_running = False
        for t in self.tasks:
            t.cancel()
        results = await asyncio.gather(*self.tasks, return_exceptions=True)
        # FIX: inspect gather results — log any non-cancellation exceptions
        for r in results:
            if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
                logger.error(f"Worker task raised on shutdown: {r}")


# ============================================================================
# PROVISIONAL STORE — FIX: TTL eviction, deep-copy export, job_id validation
# ============================================================================

class ProvisionalStore:
    """Time-bounded volatile cache for fast provisional verdicts."""

    def __init__(self, ttl_seconds: int = 300, max_capacity: int = 5000):
        self.provisionals: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self.ttl_seconds = ttl_seconds
        self.max_capacity = max_capacity

    def store(self, patient_id: str, job_id: str, risk_score: float, regime: str) -> None:
        self._evict_expired()
        if len(self.provisionals) >= self.max_capacity:
            self.provisionals.popitem(last=False)  # FIX: bounded growth, FIFO eviction

        self.provisionals[patient_id] = {
            "job_id": job_id,
            "risk_score": risk_score,
            "regime": regime,
            "is_provisional": True,
            "stored_at": datetime.now(timezone.utc),
        }

    def get(self, patient_id: str) -> Optional[Dict[str, Any]]:
        self._evict_expired()
        return self.provisionals.get(patient_id)

    def reconcile(self, patient_id: str, job_id: str, final_result: Dict[str, Any]) -> bool:
        """FIX: validates job_id matches before reconciling; logs + returns False if unknown."""
        self._evict_expired()
        entry = self.provisionals.get(patient_id)
        if entry is None:
            logger.warning(f"reconcile: unknown patient {patient_tag(patient_id)} (job {job_id})")
            return False
        if entry.get("job_id") != job_id:
            logger.warning(f"reconcile: job_id mismatch for {patient_tag(patient_id)} (expected {entry.get('job_id')}, got {job_id})")
            return False

        entry["is_provisional"] = False
        entry["final_result"] = final_result
        entry["reconciled_at"] = datetime.now(timezone.utc)
        return True

    def export_all(self) -> Dict[str, Any]:
        """FIX: deep copy — callers cannot mutate internal state via export."""
        return copy.deepcopy(dict(self.provisionals))

    def _evict_expired(self) -> None:
        now = datetime.now(timezone.utc)
        expired = [
            k for k, v in self.provisionals.items()
            if (now - v["stored_at"]).total_seconds() > self.ttl_seconds
        ]
        for k in expired:
            self.provisionals.pop(k, None)


# ============================================================================
# OBSERVE ENGINE (Main Orchestrator)
# ============================================================================

class ObserveClinicalEngine:
    """Main orchestrator: select → evaluate → fuse → policy → audit."""

    ENGINE_MAP = {
        "heuristic": RiskAdapters.heuristic,
        "bayesian": RiskAdapters.zscore_deviation,
        "trajectory": RiskAdapters.trajectory,
        "drift": RiskAdapters.drift,
        "behavioral": RiskAdapters.behavioral_vaccine,
        "adversarial": RiskAdapters.adversarial,
        "physiological_reserve": RiskAdaptersPhysiological.physiological_reserve,
    }

    def __init__(self, max_tracked_patients: int = 10000, enable_kalman: bool = False,
                 cassette=None, on_degraded=None, ledger_max_entries: Optional[int] = None, ledger_archive_path: Any = None):
        # Deferred import: the cassette imports this module for the engine
        # table it wraps, so binding it at module scope would be circular.
        # Defaulting here keeps every existing caller working unchanged while
        # making the domain replaceable by argument.
        if cassette is None:
            from pediatric_cassette import PediatricCassette
            cassette = PediatricCassette()
        self._cassette = cassette
        # Unbounded and in memory unless a bound and an archive are given (decision D11: the production profile requires them).
        self.audit_ledger = ImmutableAuditLedger(max_entries=ledger_max_entries, archive_path=ledger_archive_path,
                                                 on_error=self._ledger_error)
        self.scheduler = AsyncJobScheduler(num_workers=2)
        self.provisional_store = ProvisionalStore()
        # PER-PATIENT STATE: escalation policy + entropy are keyed by patient_id.
        # CRITICAL FIX: previously these were single shared instances, so one
        # patient's escalation_locked cooldown would suppress a DIFFERENT patient's
        # critical escalation — a patient-safety defect in any multi-bed setting.
        #
        # BOUNDED GROWTH: a long-running monitor would otherwise accumulate per-patient
        # state forever. We cap tracked patients and evict the least-recently-assessed
        # patient (LRU) once the cap is hit. Eviction only drops cooldown/entropy state,
        # never audit records (those live in the immutable ledger). A re-appearing patient
        # starts with a fresh STABLE policy, so only a patient whose policy already IS a
        # fresh STABLE baseline (STABLE regime, no escalation lock) may be evicted: evicting
        # a CRITICAL or escalation-locked patient would silently reset its tracked state.
        # If no such patient exists the cap is exceeded rather than reset a tracked
        # patient (memory over a silent safety reset). Each eviction is written to the
        # audit ledger as STATE_EVICTED.
        self._max_tracked_patients = max_tracked_patients
        # Housekeeping that failed without failing an assessment (an eviction record that could not be written). Kept in
        # memory (the last 100) and given to `on_degraded(event)` so a person can be told; the hook is called outside the
        # state lock and a hook that raises is logged, never raised.
        self.degraded_events: "deque" = deque(maxlen=100)
        self.degraded_dropped = 0                       # events pushed out of the last 100 (the count is never lost)
        self._degraded_pending: "deque" = deque()      # a deque: appended from inside the ledger and the state lock, so no lock
        self._on_degraded = on_degraded
        self._degraded_lock = threading.Lock()          # guards the dropped count only; nothing else is taken inside it
        if self.audit_ledger.recovered is not None:    # the archive of an earlier run ended in a half-written line
            self._degraded(dict(self.audit_ledger.recovered))
        self._patient_policies: "OrderedDict[str, EscalationPolicy]" = OrderedDict()
        self._patient_entropy: Dict[str, float] = {}
        # Head of each subject's verdict-state chain. Evicted with the policy
        # state, so a subject that returns after eviction starts a new chain
        # (predecessor ""); the audit ledger still holds every commitment.
        self._state_commitments: Dict[str, str] = {}
        # Reading time of the last page a data-integrity fault caused for each
        # subject, per page kind ("sensor", "bypass"); see _fault_page. The
        # EscalationPolicy is never written on such a reading, so it cannot
        # carry this dedup. Evicted with the policy.
        self._patient_fault_paged: Dict[str, Dict[str, datetime]] = {}
        # (timestamp, whether a hard rule fired) for each of a subject's last few readings (the window the cassette
        # names). Evicted with the policy, but never while a hard rule is still pending confirmation.
        self._patient_hard_rule_recent: Dict[str, List[Tuple[Any, bool]]] = {}
        # FIX(red-team / concurrency): the per-patient OrderedDict + entropy dict are
        # mutated during evaluate(). Safe under a single asyncio loop (no await inside
        # evaluate), but a thread pool / multiple loops could corrupt them mid-resize.
        # This lock makes the structural mutations thread-safe; behavior is identical
        # single-threaded. NOTE: per-patient *logical* serialization (two readings for the
        # SAME patient in flight) is still the caller's responsibility — see README.
        self._state_lock = threading.Lock()

        # OPTIONAL (new learning): per-patient Kalman trajectory tracker. Off by default
        # so baseline behavior + determinism guarantees are untouched. When enabled,
        # a stateful "trajectory_kalman" adapter joins fusion (see evaluate()).
        self._enable_kalman = enable_kalman
        self._patient_kalman: "OrderedDict[str, PatientKalmanTracker]" = OrderedDict()

    @property
    def cassette(self):
        """The domain this engine runs (read-only), so a deployment can show which settings are in force."""
        return self._cassette

    def _get_kalman(self, patient_id: str) -> "PatientKalmanTracker":
        with self._state_lock:
            if patient_id not in self._patient_kalman:
                self._patient_kalman[patient_id] = PatientKalmanTracker(
                    self._cassette.channel_model())
            self._patient_kalman.move_to_end(patient_id)
            while len(self._patient_kalman) > self._max_tracked_patients:
                self._patient_kalman.popitem(last=False)  # drop LRU
            return self._patient_kalman[patient_id]

    def _touch_patient(self, patient_id: str) -> None:
        """Mark patient as most-recently-used and evict evictable LRU patients if over capacity.

        Only a patient (other than the current one) whose policy is a fresh STABLE
        baseline (STABLE regime, escalation lock clear) is evicted. If none exists,
        every patient is kept: memory over a silent safety reset.
        """
        events: List[Dict[str, Any]] = []
        with self._state_lock:
            if patient_id in self._patient_policies:
                self._patient_policies.move_to_end(patient_id)
            while len(self._patient_policies) > self._max_tracked_patients:
                evicted_id = next(
                    (pid for pid, pol in self._patient_policies.items()
                     if pid != patient_id
                     and pol.current_regime == OperationalRegime.STABLE
                     and not pol.escalation_locked
                     # a lone hard rule is waiting for the next reading to confirm it: forgetting it here would
                     # silence the one case the confirmation window exists to catch
                     and not any(fired for _, fired in self._patient_hard_rule_recent.get(pid, ()))),
                    None,
                )
                if evicted_id is None:
                    break  # nothing safely evictable: keep them all
                del self._patient_policies[evicted_id]
                self._patient_entropy.pop(evicted_id, None)
                self._state_commitments.pop(evicted_id, None)
                self._patient_fault_paged.pop(evicted_id, None)
                self._patient_hard_rule_recent.pop(evicted_id, None)
                try:
                    self.audit_ledger.append(
                        evicted_id, "STATE_EVICTED",
                        {"reason": "lru_capacity", "cap": self._max_tracked_patients},
                    )
                except Exception as exc:  # noqa: BLE001 - housekeeping: one patient's eviction record must not fail another's assessment
                    events.append({"kind": "state_evicted_write_failed", "patient_id": evicted_id,
                                   "error": f"{type(exc).__name__}: {exc}"})
        for event in events:
            self._degraded(event)

    def _degraded(self, event: Dict[str, Any]) -> None:
        """Record and log housekeeping that failed, and queue it for the hook. Never raises and never calls the hook: this runs
        in the middle of an assessment, and a slow or re-entrant hook there would widen races with other evaluations."""
        with self._degraded_lock:
            if len(self.degraded_events) == self.degraded_events.maxlen:
                self.degraded_dropped += 1
            self.degraded_events.append(event)
        logger.critical("OBSERVE housekeeping failed (%s: %s); the assessment that triggered it continues",
                        event.get("kind"), event.get("error"))
        self._degraded_pending.append(event)

    def _ledger_error(self, event: Dict[str, Any]) -> None:
        """The ledger could not write its archive; the entries stayed in memory (see ImmutableAuditLedger)."""
        self._degraded(dict(event))

    def _flush_degraded(self) -> None:
        """Give queued housekeeping failures to the hook, after the assessment that found them has finished and with no lock
        held. A hook that raises is logged, never raised; a hook may call back into this engine."""
        pending = []
        while True:
            try:
                pending.append(self._degraded_pending.popleft())
            except IndexError:
                break
        if self._on_degraded is None:
            return
        for event in pending:
            try:
                self._on_degraded(dict(event))
            except Exception as exc:  # noqa: BLE001
                logger.critical("OBSERVE degraded-event hook failed: %s: %s", type(exc).__name__, exc)

    # -- evaluation is all-or-nothing for a patient's tracked state ---------------------------------------------------
    def _snapshot_tracked_state(self, subject: str) -> Dict[str, Any]:
        """What this subject's tracked state is right now, so a failed evaluation can put it back.

        The hard-rule history is deliberately not in it: that only ever makes a later hard rule confirm sooner, and a
        reading already in it is never its own repeat (a retried reading carries the same timestamp)."""
        with self._state_lock:
            policy = self._patient_policies.get(subject)
            paged = self._patient_fault_paged.get(subject)
            kalman = self._patient_kalman.get(subject)
            snap = {
                "policy": _ABSENT if policy is None else copy.copy(policy),
                "entropy": self._patient_entropy.get(subject, _ABSENT),
                "commitment": self._state_commitments.get(subject, _ABSENT),
                "fault_paged": _ABSENT if paged is None else dict(paged),
            }
        try:  # the tracker is the one costly copy, so it is made outside the lock that serialises every patient
            snap["kalman"] = _ABSENT if kalman is None else copy.deepcopy(kalman)
        except Exception:  # noqa: BLE001 - a tracker that cannot be copied is dropped on rollback: it restarts
            snap["kalman"] = _DROP
        return snap

    def _restore_tracked_state(self, subject: str, snapshot: Dict[str, Any]) -> None:
        """Put the subject's tracked state back as `_snapshot_tracked_state` found it.

        `evaluate` moves a patient's escalation state (tracked regime, post-escalation lock, state-commitment head)
        BEFORE it fingerprints and writes the reading to its ledger. A crash part way left the state ahead of any
        record: the patient was marked "already escalated, locked" for a reading no ledger holds, so the next
        critical reading was swallowed as a repeat. Undoing the crashed evaluation is exact in both directions: a
        crash after the state moved is as if it never ran (the next reading escalates again, a repeat page and
        never silence), and a crash before it moved changes nothing (a patient already tracked at CRITICAL stays
        CRITICAL; nothing falls silently). Nothing is written to the audit ledger: it may be what failed."""
        stores = {"policy": self._patient_policies, "entropy": self._patient_entropy,
                  "commitment": self._state_commitments, "fault_paged": self._patient_fault_paged,
                  "kalman": self._patient_kalman}
        with self._state_lock:
            if snapshot["policy"] is not _ABSENT and subject not in self._patient_policies:
                # Another evaluation evicted this patient while this one ran (only a calm, unlocked patient is ever
                # evicted, and the ledger says so with STATE_EVICTED). Bringing the old state back would put the store
                # over its cap and chain the next record onto a head the ledger has already retired.
                for store in stores.values():
                    store.pop(subject, None)
                return
            for name, store in stores.items():
                saved = snapshot[name]
                if saved is _ABSENT or saved is _DROP:
                    store.pop(subject, None)
                else:
                    store[subject] = saved

    def _get_policy(self, patient_id: str) -> EscalationPolicy:
        with self._state_lock:
            if patient_id not in self._patient_policies:
                self._patient_policies[patient_id] = EscalationPolicy()
        self._touch_patient(patient_id)
        with self._state_lock:
            # Another evaluation may have evicted this patient between the two sections (only a calm, unlocked patient is ever
            # evicted, so a fresh policy is exactly what eviction would have left): never fail this assessment for it.
            policy = self._patient_policies.get(patient_id)
            if policy is None:
                policy = self._patient_policies[patient_id] = EscalationPolicy()
            return policy

    def _provenance(self) -> Dict[str, Any]:
        """What produced a decision besides its inputs: the core's calibration
        version and the cassette's identity. Part of the fingerprinted payload.

        A cassette that was built with a non-default setting may expose
        `identity_extras` (a dict); it is recorded under the cassette identity so a
        decision made under that setting is distinguishable in the stored entry and
        in the fingerprint. A cassette with no extras, or none at all, adds nothing to
        the cassette identity. (Every entry now also records `logic_version`, below: that
        changed every recorded fingerprint once, deliberately; decision D9.)"""
        identity = {"name": str(getattr(self._cassette, "name", "")),
                    "version": str(getattr(self._cassette, "version", ""))}
        extras = getattr(self._cassette, "identity_extras", None)
        if isinstance(extras, dict):
            for key in sorted(extras):
                identity[str(key)] = str(extras[key])
        # What the scoring code and the domain's rules DO, as a digest (logic_stamp): a change to a point value, a syndrome
        # threshold or a gate cutoff inside a function changes it, which the parameter-set version alone cannot see. One
        # value for the core and the cassette together, so a record says which behaviour made it. Decision D9.
        logic = getattr(self, "_logic_version", None)
        if logic is None:                                   # parsing source is not free: once per engine, not per reading
            parts = [ENGINE_LOGIC_DIGEST]
            if type(self).__module__ != __name__:           # an engine subclass is its own code
                parts.append(module_logic_digest(type(self).__module__))
            parts.append(module_logic_digest(type(self._cassette).__module__))   # the cassette's module, hook or no hook
            cassette_logic = cassette_optional_member(self._cassette, "logic_digest")
            if cassette_logic:
                parts.append(str(cassette_logic()))
            logic = hashlib.sha256("|".join(parts).encode()).hexdigest()
            self._logic_version = logic
        return {
            "parameter_set_version": PARAMETER_SET_VERSION,
            "logic_version": logic,
            "cassette": identity,
        }

    def _commit_state(self, subject: str, decision_fingerprint: str) -> Tuple[str, str]:
        """Chain this verdict's state onto the subject's previous one.

        Returns (predecessor_state_commitment, state_commitment). The head
        moves under the state lock; two readings for the same subject in
        flight at once are still the caller's to serialize (see README).
        """
        with self._state_lock:
            predecessor = self._state_commitments.get(subject, "")
            commitment = compute_state_commitment(predecessor, verdict_state(subject, decision_fingerprint))
            self._state_commitments[subject] = commitment
        return predecessor, commitment

    def _fault_page(self, subject: str, timestamp: datetime, crossed_up: bool, bypass: bool) -> bool:
        """Whether a reading with a data-integrity fault pages. Never writes the policy.

        Two page kinds, each deduplicated per subject for ESCALATION_LOCK_SECONDS
        of reading time. "sensor": the fault lifts a subject tracked below
        WARNING to a reported WARNING (crossed_up). "bypass": a hard rule or
        syndrome fired on a channel that is still valid; it pages whatever the
        tracked regime. A bypass page also stamps "sensor", since it surfaced
        the fault too; a sensor page never silences a later bypass.
        """
        if not (crossed_up or bypass):
            return False
        kind = "bypass" if bypass else "sensor"
        with self._state_lock:
            stamps = self._patient_fault_paged.setdefault(subject, {})
            if kind in stamps:
                try:
                    cooled = (timestamp - stamps[kind]).total_seconds() >= ESCALATION_LOCK_SECONDS
                except (TypeError, AttributeError):
                    # The window cannot be measured: a reading time that is
                    # missing, naive against aware, or not a datetime. A
                    # repeated sensor page is held, so a sustained probe fault
                    # is not a page storm; a bypass still pages, so an
                    # emergency on a working channel is never swallowed. The
                    # window restarts from this reading, so once the feed's
                    # times are comparable again a hold lasts one window at most.
                    stamps[kind] = timestamp
                    cooled = bypass
                if not cooled:
                    return False
            stamps[kind] = timestamp
            if bypass:
                stamps["sensor"] = timestamp
        return True

    def select_engines(self, vitals: VitalsSnapshot) -> List[str]:
        """Which engines to run. The rule is the DOMAIN's, not the core's.

        Kept as a method because callers and tests use it, but the body now
        lives in the cassette. Verified equal to the original across a swept
        input space before the move (test_cassette_seam.py).
        """
        entropy = self._patient_entropy.get(self._cassette.subject_id(vitals), 0.0)
        return self._cassette.select_engines(vitals, entropy)

    def evaluate(self, vitals: VitalsSnapshot) -> FusedVerdict:
        """Fast synchronous evaluation: validate → select → run → fuse → policy → audit.

        All-or-nothing for the patient's tracked state: if the evaluation raises at any point, the escalation state, entropy,
        state-commitment head, fault-page stamps and trajectory tracker are put back as they were when it began (see
        `_restore_tracked_state`), so a crash can neither swallow the patient's next critical reading nor drop a real tracked
        escalation. The exception is re-raised unchanged."""
        subject = self._cassette.subject_id(vitals)
        snapshot = self._snapshot_tracked_state(subject)
        try:
            return self._evaluate(vitals)
        except BaseException:
            self._restore_tracked_state(subject, snapshot)
            raise
        finally:
            self._flush_degraded()

    def _evaluate(self, vitals: VitalsSnapshot) -> FusedVerdict:
        subject = self._cassette.subject_id(vitals)
        policy = self._get_policy(subject)
        prior_regime = policy.current_regime  # what was tracked before this reading moves anything

        # DATA-INTEGRITY GATE (FIX, red-team R1/R2): a non-finite or physically
        # impossible reading is a sensor/data fault, not a clinical state. It must
        # NEVER be scored as 'stable'. Report at least WARNING so a human checks the
        # patient/sensor; the page is deduplicated (_fault_page on the overlay below,
        # the policy lock on _fault_verdict). Deterministic on the (invalid) inputs.
        # PARTIAL ASSESSMENT (ported from OBSERVE, T2b): a cassette that supplies
        # mask_faults hands back the reading with its faulted channels made
        # inert, so the channels that still work are scored and the fault is
        # overlaid below; None from it means nothing is left to score. A
        # cassette without it keeps the plain fault verdict.
        faults = self._cassette.validate(vitals)
        unassessable = bool(faults)
        nothing_assessable = False
        recorded = vitals  # the reading as it arrived, NaN and all
        if unassessable:
            mask_faults = cassette_optional_member(self._cassette, "mask_faults")
            if mask_faults is None:
                return self._fault_verdict(vitals, policy, faults)
            assessed = mask_faults(vitals, faults)
            nothing_assessable = assessed is None
            if not nothing_assessable:
                vitals = assessed

        # CONTEXT SANITIZATION (FIX, red-team R-CTX): context was an unvalidated
        # trust boundary. A non-numeric value (e.g. age_months="?") crashed
        # scoring; an out-of-range value subtly skewed it. Sanitize at this
        # boundary so every engine downstream sees only clean numeric context.
        # Dropped values are treated as absent, which the engines already handle.
        cleaned_context, _context_notes = sanitize_context(
            vitals.context,
            self._cassette.context_bounds(),
            self._cassette.context_list_bounds(),
        )
        if cleaned_context is not vitals.context:
            vitals = replace(vitals, context=cleaned_context)

        selected = [] if nothing_assessable else self.select_engines(vitals)
        engines = self._cassette.engines()
        outputs = [engines[name](vitals) for name in selected]

        # OPTIONAL (new learning): stateful Kalman trajectory adapter joins fusion when
        # enabled. Deterministic per patient (sequence-dependent). Abstains during warm-up.
        # Never on an unassessable reading: a placeholder is not a measurement.
        if self._enable_kalman and not unassessable:
            kr = self._get_kalman(subject).update(
                values=self._cassette.channels(vitals), timestamp=vitals.timestamp,
            )
            outputs.append(RiskOutput(
                "trajectory_kalman", kr["score"], kr["confidence"],
                regime_distribution(kr["score"]), list(kr["triggered"]),
                datetime.now(timezone.utc), dict(kr["details"]), abstained=bool(kr["abstained"]),
            ))
            selected = selected + ["trajectory_kalman"]

        fused_risk, entropy, regime_probs, rationale = ConfidenceWeightedFusion.fuse(outputs)
        if not unassessable:  # masked-data entropy must not pick the next reading's engines
            with self._state_lock:
                self._patient_entropy[subject] = entropy

        max_regime_name = max(regime_probs, key=regime_probs.get)
        candidate_regime = OperationalRegime(max_regime_name)

        # CLINICAL SAFETY BYPASS: two triggers skip dwell/hysteresis entirely —
        #   (1) a heuristic hard rule (risk >= 0.5). CRITICAL_O2 reaches it alone (it scores 0.5). HYPOTHERMIA scores 0.4,
        #       so on its own it does NOT; it becomes one only with another finding that lifts the score to 0.5 or more
        #       (for example a raised respiratory rate, +0.15). See test_hypothermia_scoring.py, and
        #   (2) a confirmed dangerous clinical syndrome from the behavioral adapter
        #       (septic shock / respiratory distress / hypovolemic shock).
        # Dwell exists to damp noise-driven thrashing on borderline multi-engine
        # disagreement — but neither a CRITICAL_O2 reading nor a named shock syndrome
        # is noise. Both demand immediate escalation, not a second confirming reading.
        # WHAT IS NEVER NOISE IS THE DOMAIN'S CALL, NOT THE CORE'S. This was a
        # literal 0.5 against an engine named "heuristic" -- both facts about
        # pediatrics, sitting in the core. Worse, it was a local variable, so
        # no test could put a value into it: mutation on 2026-09-10 showed the
        # trigger could move 0.5 -> 0.9 with the whole suite still green.
        # As a cassette method it is callable, and covered in test_cassette_seam.
        hard_rule_fired = self._cassette.hard_rule_fired(outputs)
        syndrome_fired = any(
            "DANGEROUS_PATTERN:" in r
            for o in outputs for r in o.triggered_rules
        )
        bypass = hard_rule_fired or syndrome_fired
        # What holds the WARNING floor even when fusion rates the reading lower. A named syndrome is a conjunction of
        # vitals, not one sensor, so it always does. A hard rule does once it is confirmed: it fired again within the
        # window, or another channel is abnormal beside it (an artefact on one sensor does not raise a child's
        # respiratory rate or temperature), or the window is 1 (the clinician chose to wait for nothing). A lone,
        # uncorroborated hard-rule reading is judged exactly as before: it may be an artefact, and the next reading
        # decides. The domain says how many readings make a repeat and what corroboration is.
        window_of = cassette_optional_member(self._cassette, "hard_rule_confirm_window")
        window = max(1, int(window_of())) if window_of else HARD_RULE_CONFIRM_WINDOW
        corroborated_by = cassette_optional_member(self._cassette, "hard_rule_corroborated")
        corroborated = bool(hard_rule_fired and corroborated_by and corroborated_by(outputs))
        with self._state_lock:
            # A reading seen again (same timestamp: a retransmission, a replay, a retry after a crash) replaces its
            # earlier entry and is never its own repeat; and only a hard rule on an EARLIER reading counts as one. A
            # timestamp that cannot be ordered against the history counts: that is the direction that escalates.
            now = vitals.timestamp
            recent = [e for e in self._patient_hard_rule_recent.get(subject, []) if e[0] != now]

            def _earlier_firing(entry) -> bool:
                try:
                    return bool(entry[1]) and entry[0] < now
                except TypeError:
                    return bool(entry[1])
            repeated = window > 1 and any(_earlier_firing(e) for e in recent[-(window - 1):])
            hard_rule_confirmed = hard_rule_fired and (window <= 1 or repeated or corroborated)
            self._patient_hard_rule_recent[subject] = (recent + [(now, hard_rule_fired)])[-window:]
        hold_floor = syndrome_fired or hard_rule_confirmed

        if unassessable:
            # FROZEN POLICY: read, never written, on a faulted reading. Placeholder
            # data must neither bump, lock, stall nor downgrade the real-signal
            # state. Report at least WARNING and never below the tracked regime.
            final_regime = _max_severity(candidate_regime, OperationalRegime.WARNING, policy.current_regime)
            crossed_up = _REGIME_SEVERITY[policy.current_regime] < _REGIME_SEVERITY[OperationalRegime.WARNING]
            escalation = self._fault_page(subject, recorded.timestamp, crossed_up, bypass)
            bypass_label = cassette_label(self._cassette, "safety_bypass")
            if bypass:
                reason = "hard-rule" if hard_rule_fired else "dangerous-syndrome"
                all_triggered_bypass_note = [
                    f"{bypass_label}: {reason} trigger on a valid channel during a data-integrity fault"]
            elif nothing_assessable:
                all_triggered_bypass_note = [f"{bypass_label}: data-integrity fault skipped scoring"]
            else:
                all_triggered_bypass_note = []
            fused_risk = max(fused_risk, REGIME_RISK_FLOOR[final_regime.value])  # every call, not only a change
        elif bypass and (hold_floor or candidate_regime.value in ("warning", "critical")):
            # A bypass raises the regime and never lowers it: a patient tracked at CRITICAL stays CRITICAL
            # when a later reading's bypass rates only WARNING. Any move UP is an escalation event, WARNING to
            # CRITICAL included (it used to be one only from STABLE or CAUTION, so a worsening patient
            # changed regime and raised no event). A confirmed hard rule or a named syndrome holds WARNING even
            # when fusion rated the reading lower: the fusion averages axes that do not all see the danger.
            lifted = _REGIME_SEVERITY[candidate_regime] < _REGIME_SEVERITY[OperationalRegime.WARNING]
            final_regime = _max_severity(candidate_regime, OperationalRegime.WARNING, policy.current_regime)
            if lifted:  # only reachable with hold_floor; the risk is floored to match so score and regime agree
                fused_risk = max(fused_risk, REGIME_RISK_FLOOR[final_regime.value])
            escalation = _REGIME_SEVERITY[final_regime] > _REGIME_SEVERITY[policy.current_regime]
            policy.current_regime = final_regime
            policy.pending_regime = None
            policy.dwell_count = 0
            if escalation:
                policy.escalation_locked = True
                policy.last_escalation_time = vitals.timestamp
            reason = "hard-rule" if hard_rule_fired else "dangerous-syndrome"
            bypass_label = cassette_label(self._cassette, "safety_bypass")
            all_triggered_bypass_note = [f"{bypass_label}: {reason} trigger skipped dwell confirmation"]
            if lifted:
                if syndrome_fired and not hard_rule_confirmed:
                    reason = "dangerous-syndrome"                     # the note names what actually held the floor
                why = "a named syndrome" if syndrome_fired and not hard_rule_confirmed else (
                    "corroborated by another abnormal channel" if corroborated else
                    "confirmed within the window" if repeated else "window of 1")
                all_triggered_bypass_note.append(
                    f"{bypass_label}: {reason} trigger ({why}) held the regime at WARNING against a lower fused regime")
        else:
            final_regime, escalation = policy.evaluate(candidate_regime, vitals.timestamp)
            all_triggered_bypass_note = []

        # A floor the domain sets on the REPORTED regime (for example a patient outside the supported population). It
        # follows the normal tracking above, so a tracked CRITICAL is still held; it never writes the policy, never
        # lowers anything, and pages at most once per window (the same dedup a sensor fault uses).
        floor_of = cassette_optional_member(self._cassette, "regime_floor")
        floor = floor_of(recorded) if floor_of else None
        floor_notes: List[str] = []
        # Notes the domain wants beside the verdict that change no regime (for example a probe that may be off).
        notes_of = cassette_optional_member(self._cassette, "advisory_notes")
        advisory_notes = list(notes_of(recorded)) if notes_of else []
        # The floor is a standing condition (a patient who stays out of the supported population stays so), so it pages
        # ONCE, when it first applies, and again only after a reading that is back in scope. It does not page on a
        # timer: a timed dedup would re-page an adult every window for as long as they are monitored.
        with self._state_lock:
            if floor:
                stamps = self._patient_fault_paged.setdefault(subject, {})
                first_time = "population" not in stamps
                stamps.setdefault("population", recorded.timestamp)
            else:
                first_time = False
                stamps = self._patient_fault_paged.get(subject)
                if stamps:
                    stamps.pop("population", None)
        if floor:
            floor_value, floor_note = floor
            floor_notes.append(floor_note)
            floor_regime = OperationalRegime(floor_value)
            if _REGIME_SEVERITY[final_regime] < _REGIME_SEVERITY[floor_regime]:
                final_regime = floor_regime
                fused_risk = max(fused_risk, REGIME_RISK_FLOOR[final_regime.value])
                if first_time and not escalation:
                    escalation = True

        if escalation:
            moved_up_from_escalated = (_REGIME_SEVERITY[prior_regime] >= _REGIME_SEVERITY[OperationalRegime.WARNING]
                                       and _REGIME_SEVERITY[final_regime] > _REGIME_SEVERITY[prior_regime])
            escalation_kind = "severity_increase" if moved_up_from_escalated else "new_escalation"
        elif not unassessable and _REGIME_SEVERITY[final_regime] < _REGIME_SEVERITY[prior_regime]:
            escalation_kind = "de_escalation"
        else:
            escalation_kind = ""

        fault_notes = [f"DATA_INTEGRITY_FAULT: {f}" for f in faults]
        all_triggered = (fault_notes + all_triggered_bypass_note + floor_notes + advisory_notes
                         + [r for o in outputs for r in o.triggered_rules])
        avg_confidence = sum(o.confidence for o in outputs) / len(outputs) if outputs else 0.0
        if unassessable:
            avg_confidence *= UNASSESSABLE_CONFIDENCE_PENALTY

        # Decision-relevant payload — wall-clock-free, so the fingerprint is reproducible.
        decision_data = {
            "vitals": asdict(recorded if unassessable else vitals),
            "selected_engines": selected,
            "outputs": [{"engine": o.engine_name, "risk": o.risk_score, "confidence": o.confidence, "rules": o.triggered_rules} for o in outputs],
            "verdict": {"risk_score": fused_risk, "regime": final_regime.value, "escalation_required": escalation, "entropy": entropy},
            **self._provenance(),
        }
        if all_triggered_bypass_note:  # present only then, so a clean entry keeps its shape
            decision_data["safety_bypass"] = list(all_triggered_bypass_note)
        if advisory_notes:  # likewise
            decision_data["advisory_notes"] = list(advisory_notes)
        if floor_notes:  # present only then, so an entry nothing floored keeps its shape
            decision_data["regime_floor"] = list(floor_notes)
        if escalation_kind in ("severity_increase", "de_escalation"):  # only the kinds this change adds
            decision_data["escalation_kind"] = escalation_kind
            decision_data["previous_regime"] = prior_regime.value
        if unassessable:  # present only then, so a clean entry keeps its shape
            decision_data["validation_faults"] = list(faults)
            decision_data["verdict"]["unassessable"] = True
            decision_data["assessed_vitals"] = None if nothing_assessable else asdict(vitals)
        fingerprint = decision_fingerprint(decision_data)
        predecessor, commitment = self._commit_state(subject, fingerprint)

        verdict = FusedVerdict(
            risk_score=fused_risk,
            regime=final_regime,
            confidence=avg_confidence,
            entropy=entropy,
            active_engines=selected,
            triggered_rules=all_triggered,
            timestamp=datetime.now(timezone.utc),
            escalation_required=escalation,
            decision_fingerprint=fingerprint,
            parameter_set_version=PARAMETER_SET_VERSION,
            predecessor_state_commitment=predecessor,
            state_commitment=commitment,
            validation_faults=list(faults),
            unassessable=unassessable,
            escalation_kind=escalation_kind,
            previous_regime=prior_regime.value,
        )

        audit_hash = self.audit_ledger.append(
            subject, cassette_label(self._cassette, "record_kind"),
            {**decision_data, "decision_fingerprint": fingerprint,
             "predecessor_state_commitment": predecessor, "state_commitment": commitment},
        )
        verdict.audit_hash = audit_hash

        # The ledger now holds this reading and the state-commitment head has moved with it. From here a failure must not
        # roll the state back (that would fork the commitment chain), so a log handler that raises cannot fail the
        # assessment: logging is the one thing after the write, and it is never allowed to be fatal.
        try:
            if unassessable:
                logger.warning(f"DATA_INTEGRITY_FAULT: subject={patient_tag(subject)} faults={faults} "
                               f"assessed={selected} regime={final_regime.value}")
            if escalation:
                logger.info(f"ESCALATION: subject={patient_tag(subject)} regime={final_regime.value} risk={fused_risk:.2f}")
        except Exception:  # noqa: BLE001 - see above
            pass

        return verdict

    def _fault_verdict(self, vitals: VitalsSnapshot, policy: "EscalationPolicy", faults: List[str]) -> FusedVerdict:
        """Build the verdict for a data-integrity fault (invalid telemetry).

        Routes an untrustworthy reading to an immediate WARNING escalation rather than
        letting it score as a confident 'stable'. Severity (warn+escalate) is the safe
        default for a pediatric early-warning system; a quieter sensor-fault channel is
        advisable in production (configurable — see README).

        Reached only when the cassette supplies no mask_faults; a cassette that
        supplies one takes the partial-assessment overlay in evaluate() instead.
        """
        subject = self._cassette.subject_id(vitals)
        escalation = policy.current_regime.value in ("stable", "caution")
        policy.current_regime = OperationalRegime.WARNING
        policy.pending_regime = None
        policy.dwell_count = 0
        if escalation:
            policy.escalation_locked = True
            policy.last_escalation_time = vitals.timestamp

        bypass_note = f'{cassette_label(self._cassette, "safety_bypass")}: data-integrity fault skipped scoring'
        triggered = [bypass_note]
        triggered += [f"DATA_INTEGRITY_FAULT: {f}" for f in faults]

        decision_data = {
            "vitals": asdict(vitals),
            "selected_engines": [],
            "outputs": [],
            "verdict": {"risk_score": 0.0, "regime": "warning", "escalation_required": escalation,
                        "entropy": 0.0, "data_integrity_fault": True},
            "safety_bypass": [bypass_note],
            **self._provenance(),
        }
        fingerprint = decision_fingerprint(decision_data)
        predecessor, commitment = self._commit_state(subject, fingerprint)
        audit_hash = self.audit_ledger.append(
            subject, cassette_label(self._cassette, "record_kind"),
            {**decision_data, "decision_fingerprint": fingerprint,
             "predecessor_state_commitment": predecessor, "state_commitment": commitment},
        )
        logger.warning(f"DATA_INTEGRITY_FAULT: subject={patient_tag(subject)} faults={faults}")
        return FusedVerdict(
            risk_score=0.0, regime=OperationalRegime.WARNING, confidence=0.0, entropy=0.0,
            active_engines=[], triggered_rules=triggered, timestamp=datetime.now(timezone.utc),
            escalation_required=escalation, decision_fingerprint=fingerprint, audit_hash=audit_hash,
            parameter_set_version=PARAMETER_SET_VERSION,
            predecessor_state_commitment=predecessor, state_commitment=commitment,
            validation_faults=list(faults), unassessable=True,
        )


# What the scoring code DOES, as one digest (see logic_stamp). Defined here, at the end, and recorded in every decision's
# provenance. It hashes WHOLE MODULES, not a list of functions: this module, the Kalman tracker, the cassette seam and the stamp
# itself, so a module-level constant (the severity order, the engine table, the context bounds, the Kalman tuning) or a helper the
# scoring reads cannot be missed. (A first version hashed a hand-picked list of functions; an independent review found 13
# clinically meaningful edits it did not see.) Editing a comment, a docstring or a log message does not change it; changing a
# constant, a comparison or a branch anywhere in these modules does, including a change that is not clinical, which is the price of
# not missing one that is: such a change is a model change to be reviewed, and says so in the pinned fingerprints.
ENGINE_LOGIC_COVERS: Tuple[str, ...] = (__name__, _kalman_module.__name__, _cassette_module.__name__, _logic_stamp_module.__name__)
ENGINE_LOGIC_DIGEST: str = logic_digest(
    _sys.modules[__name__], _kalman_module, _cassette_module, _logic_stamp_module,
    constants={"hard_rule_confirm_window_fallback": HARD_RULE_CONFIRM_WINDOW, "parameter_set_version": PARAMETER_SET_VERSION},
)

if __name__ == "__main__":
    # Smoke test: critical hypoxia + fever case
    vitals = VitalsSnapshot(
        patient_id="P001",
        timestamp=datetime.now(timezone.utc),
        heart_rate=155,
        oxygen_saturation=85.0,
        respiratory_rate=35,
        temperature=38.5,
        context={"age_months": 24, "force_heavy": True},
    )

    engine = ObserveClinicalEngine()
    verdict = engine.evaluate(vitals)
    print(f"Risk: {verdict.risk_score:.2f} | Regime: {verdict.regime.value} | Entropy: {verdict.entropy:.3f}")
    print(f"Engines run: {verdict.active_engines}")
    print(f"Triggered ({len(verdict.triggered_rules)}):")
    for r in verdict.triggered_rules:
        print(f"  - {r}")
    print(f"Audit chain valid: {engine.audit_ledger.verify_integrity()}")

    # Second call to test escalation policy dwell
    verdict2 = engine.evaluate(vitals)
    print(f"\nSecond call (dwell test): Regime={verdict2.regime.value}, Escalation pending in policy state")
