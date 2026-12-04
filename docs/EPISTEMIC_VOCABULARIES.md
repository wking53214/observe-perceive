# Epistemic status vocabularies across the stack

Six repositories label "what kind of claim is this" with their own words. Each keeps its own enum. This page is the
one translation table, and `test_epistemic_translation.py` holds the code to it (ledger item S36-100).

## The reference set

The Conservation Kernel's `EpistemicStatus` is the reference vocabulary, because the kernel is where the labels are
enforced: FACT, OBSERVATION, INFERENCE, ESTIMATED, UNKNOWN, CONFLICTED, SIMULATED, ASSUMPTION, RECOMMENDATION,
DECISION. FACT and OBSERVATION form the kernel's strong tier (`STRONG_EPISTEMIC` in `verifier.py`).

## The rule

A translation keeps or lowers confidence; it never raises it.

1. Only a word that already names a strong status (FACT, OBSERVATION) reaches the strong tier.
2. A word the table does not list, or a status that cannot be read, becomes UNKNOWN.
3. The word as declared is kept on the proposition as `declared_epistemic_status`, so a reader sees both.

## Translation used by `PerceiveConservationAdapter.EPISTEMIC`

| Declared word | Kernel status |
|---|---|
| `FACT` | `FACT` |
| `OBSERVATION` | `OBSERVATION` |
| `EXPLICIT` | `ASSUMPTION` |
| `INFERRED` | `INFERENCE` |
| `INFERENCE` | `INFERENCE` |
| `ESTIMATED` | `ESTIMATED` |
| `ASSUMPTION` | `ASSUMPTION` |
| `RECOMMENDATION` | `RECOMMENDATION` |
| `DECISION` | `DECISION` |
| `UNKNOWN` | `UNKNOWN` |
| `CONFLICTED` | `CONFLICTED` |
| `SIMULATED` | `SIMULATED` |
| any other word | `UNKNOWN` |

`EXPLICIT` means the producer declared the claim, not that it was measured, so it is a stated premise
(ASSUMPTION). Until 2026-12 it was translated to OBSERVATION, which put a declaration in the strong tier.

## Each repository's words, as of its `main`

| Repository (commit) | Where | Words | Kernel status under the table above |
|---|---|---|---|
| Conservation_Kernel (460b643) | `src/conservation_kernel/enums.py` | the reference set | itself |
| Governance_Gateway (e934c7f) | `src/governance_gateway/models.py` | FACT, INFERENCE, ASSUMPTION, RECOMMENDATION, DECISION, UNKNOWN | itself |
| TIE (fa2a418) | `src/tie/models/core.py` | EXPLICIT, INFERRED, UNKNOWN, CONFLICTED | ASSUMPTION, INFERENCE, UNKNOWN, CONFLICTED |
| GEMS (abf78c3) | `src/gems/contracts/models.py` | EXPLICIT, INFERRED, UNKNOWN, CONFLICTED | ASSUMPTION, INFERENCE, UNKNOWN, CONFLICTED |
| CCC (9f06466) | `ccc/models.py` | HISTORICAL_RECORD, EVIDENCE, INFERENCE, INTERPRETATION, SIMULATION, THEORY, UNKNOWN, CONFLICTED | INFERENCE, UNKNOWN, CONFLICTED for those three; UNKNOWN for the rest |
| WARDEN (2ba9296) | `warden/horsemen/contracts.py` (`EpistemicLabel`) | CONFIRMED, REASONED, UNKNOWN | UNKNOWN |
| ZTS (8b1b3a3) | `src/zts/cns/artifacts.py` | KNOWN, UNKNOWN, INVALID | UNKNOWN |

Words that fall to UNKNOWN lose nothing that the kernel would have trusted: the rule only ever lowers. A repository
that wants one of its words to carry more weight adds a row to the table above and a case to the test, and the rule
still applies (no word reaches FACT or OBSERVATION unless it names one).

CNS (`cns/epistemic.py`, `EpistemicState`) is not in this table. Its words (GUARANTEED, VERIFIED, IMPLEMENTED,
DESIGNED, ASSUMED, UNKNOWN, NOT_IMPLEMENTED, INTENTIONALLY_NOT_PROVIDED) say how far a capability has been built and
checked, a different question from what kind of knowledge a claim is.
