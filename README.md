# observe-perceive

**Hub of the governed action stack.** Version `1.3.0`. Python ≥ 3.11. Hard dependency: [`Conservation_Kernel`](https://github.com/wking53214/Conservation_Kernel) `@2fb3f3e`. Optional extras: Gateway, CCC, CCCb, GEMS (pinned to `f7d40fc`; see the GEMS pin row in section 4), fortress-kernel, CNS.

Pediatric sepsis monitoring is the **reference domain**, not the product boundary.

## Role Within ≡TACK

- **What it is.** The orchestrator that runs the orchestrator path (Observation, Policy, Conservation, Execution, Audit) by calling other libraries. Admission is not a stage the orchestrator runs: it is an optional door a caller opens first through `GatewayAdmissionAdapter` (`gateway_admission_adapter.py`). The orchestrator never imports Governance_Gateway or that adapter and never calls the Gateway; it only recomputes the seal on a Gateway artifact a caller passes in its context (`gateway_admission`, `gateway_scope`) before it executes. "Orchestrator path" in this README means the path this repo's own orchestrator runs when a caller invokes it, as opposed to the extracted alpha, zeta, beta, delta copies. It does not mean deployed or in use: the repo ships as a library plus demos (section 3), and Phase 0 found no ≡TACK repo that imports it (REPORTED; not re-checked across all repos).
- **Authority matrix.** Evaluation (OBSERVE fusion, PERCEIVE gates), enforcement for actions routed through its single-use execution guard, evidence generation (hash-chained execution ledger and receipts, signed when a signer is configured). Admission is Governance_Gateway's and conservation is Conservation_Kernel's. It does not issue human grants (no identity registry or grant lifecycle) and does not authenticate people.
- **Owns.** The orchestrator, execution guard, adapters, PERCEIVE and OBSERVE modules, and the execution ledger.
- **Does not own.** Admission, conservation judgment, grants, or the extracted alpha, zeta, beta, delta spine (not imported here).
- **Depends on.** Hard: Conservation_Kernel (git pin in `pyproject.toml`). Optional extras: Gateway, CCC, CCCb, GEMS, fortress-kernel, CNS (pins in `pyproject.toml`).
- **Depended on by.** None found. A grep of the ≡TACK repository clones in one workspace on 2026-12-10 found no repository that installs or imports this package (INSPECTED). OBSERVE vendors copies of some of its files (see OBSERVE's `NOTICE`) and PERCEIVE keeps recovered copies; neither installs it.
- **Fail behavior.** Closed on conservation REJECT, unissued, altered or replayed execution contexts, and a guarded PERCEIVE crash. PERCEIVE is advisory by default; the `strict` profile fails closed on policy. A clone without extras runs a shorter chain. **Bypass:** a caller who invokes the raw action function directly skips everything, and the key holder is not covered. `reconciler.py` makes that bypass visible after the fact: it joins the signed execution ledger against an effect log the deployer supplies and reports every effect with no matching authorization (and every authorization with no effect), raising a ticket for each. It detects; it does not prevent, and it is only as complete as the effect log, which must come from a source the caller cannot write to. Who may acknowledge such a ticket can be held to a live, signed role record (`actor_registry.py`). `python -m reconciler run` does this on a schedule: it prints each new violation that needs a person, keeps what it has raised in a state file, and exits 2 when a person is needed (including when the ledger does not verify or the effect log is missing).
- **Outside custody (optional).** `python -m custody_handoff run` hands each settled decision to sentinel_os, one way and on a schedule: what the ruling allowed, this gate's own account, what the effect log shows, and the receipt's hashes. Nothing readable is sent. The orchestrator does not wait for it; if sentinel_os is down, records wait in an outbox file. After that, a receipt log rewritten by its own key holder no longer matches the outside copy. It is off unless someone schedules it, and it inherits the reconciler's condition: the effect log must come from a source the gate cannot write to.
- **Fortress pin (resolved on main).** Until 2026-11-16 the `fortress` extra pinned fortress-kernel `4105ccb5`, which signed every audit record with a published default key. Main pinned `f5d15b2` from 2026-11-17, which counted any payload with a `signature` value as verified; from 2026-12-09 it pinned `f21c634`, which checks an HMAC-SHA256 under a provenance key and, with no key, verifies nothing; since 2026-12-28 it pins `d5a373c`, which keeps that check and no longer raises on an error spike in the default `energy` mode. The adapter takes its key from `audit_key` or `FORTRESS_AUDIT_KEY`, uses a random per-process key when neither is given, and in the `production` profile refuses a blank, short or published key (INSPECTED in `fortress_perceive_adapter.py`; `test_fortress_adapter_audit_key.py` passed in the run in section 4).

## Owner statements (2026-11-30)

Statements of record from the owner. They add intent and process. They change no status, validation or compliance claim made elsewhere in this README.

- **Commercial intent.** The governed action stack (≡TACK, also written STACK) is intended as a commercial product. No production customer is documented in these repositories, and every maturity, validation and compliance statement in them still stands.
- **Evidence rule.** No result counts until the owner has seen the test output or the commit. A report from an AI reviewer that had no access to the repository is not evidence: such reports have invented test runs, deployments and repository edits. A score, a "passed" count or a "complete" status given without a run is a claim to test.
- **Research material is separate.** The library also holds research documentation, including the white-paper series. The 26-paper series is a collaboration between the owner and AI, planned for publication at one paper every other week over a year. It is research documentation and is not a product claim.
- **Interim clinical metrics.** In the pediatric reference domain, thresholds and metrics are a common-sense proxy drawn from a public internet search. No clinician has reviewed them. Professional clinical review is required and is not yet done, so nothing here is for clinical use.

## 1. Pipeline Position & Role

**Orchestrator spanning Observation → Policy → Conservation → Execution → Audit, with an optional Admission door in front that the caller opens.** This repo *is* the orchestrator path, in the sense defined in the Role section above: the path its own orchestrator runs when called, not a deployed service. α/ζ/β/δ are extracted, composable twins; they are **not imported here**.

```text
Signals / artifacts
        │
        ▼
 ADMISSION (opt.)   Governance_Gateway          well-formed? scoped? digest ok?
        │      (caller-side door; the orchestrator  refusal → NOT_ADMITTED
        │       never calls it, it only re-checks   (from the adapter)
        │       the seal it is handed)
        ▼
 OBSERVATION        observe_consolidated        evidence → fused regime / Keys
        │
        ▼
 INTERLOCKS         EscalationPolicy (inline)   dwell / cooldown / bypass
        │           (ζ exists, not wired)
        ▼
 POLICY             perceive_consolidated       PERCEIVE gates (advisory default)
        │
        ▼
 OPTIONAL SCREENS   fortress-kernel             containment / slew
        │
        ▼
 CONSERVATION       Conservation_Kernel.submit  undeclared epistemic shift → REJECT
        │
        ▼
 EXECUTION          execution_guard             ISSUED context, single-use
                    caller-supplied callable    "GSA-815" in diagrams ≠ this import
        │
        ▼
 CUSTODY            ExecutionLedger + receipts  hash-chained JSONL
                    CCC (caller-side)           recurrence memory, not run by the orchestrator
```

`GovernanceOrchestrator` (`governance_orchestrator.py`, 1,389 lines on 2026-12-09) runs the chain. `governance_chain.verify_result` **re-derives commitments**; it does not trust stored strings.

## 2. Full System Scope & Architectural Depth

### Contracts (`governance_contracts.py`)

Cross-system request / decision / approval types plus **state commitments**. Contract 1.1.0+: `event_time` committed, `ingested_at` recorded, `execution_id` committed, approval self-describing, canonical result hash. Processing timestamps stay **outside** commitments on purpose (covered by receipt/ledger hashes).

### PERCEIVE (`perceive_consolidated.py`, 1,334 lines on 2026-12-09)

Policy gates under declared consensus. Historical six-gate unanimous pattern. **`PolicyEnforcementConfig` defaults to advisory** (commercial red team B2): gates record; they do not by themselves stop execution unless the orchestrator is in a strict profile. Crash of PERCEIVE is guarded (fail-closed, not silent skip). PERCEIVE ledger can persist.

**Policy approval ≠ authorization.** Explicit human authority references are required for full authorization; the kernel checks registered events.

**Two PERCEIVE designs, and which one runs here.** The orchestrator calls this file's kernel, which judges an *action request* (who wants to escalate, export or override, under which policy, about which document). The standalone [`PERCEIVE`](https://github.com/wking53214/PERCEIVE) repository is a different design that governs *state changes* (`Event`, `State`, `Manifest`); it is not on this path and is not a newer version of this file. Two of its protections were ported here because they fit a request: shape checks before words (`PolicyGates.request_shape_problems`, run inside `boundary_gate`, which every request type runs) and records that callers cannot change through what they are handed (`EventStore.replay`, `ManifestRegistry.get_manifest` and `register_manifest` copy). Its refusal-clearance lifecycle was not, because this kernel has no way to clear a refusal: a refused request stays refused. The OBSERVE-to-PERCEIVE handoff is bound by `cns_connector.HandoffBindingGate` (see `test_cns_composition.py`).

### OBSERVE (`observe_consolidated.py`, 2,282 lines on 2026-12-09)

Clinical fusion: validate → multi-assessor → fuse → regime → escalation. `RiskAdapters.heuristic` and `behavioral_vaccine` are the source α extracted. `EscalationPolicy` is the source ζ extracted. They still run **here**, on the orchestrator path. Every verdict is stamped with `PARAMETER_SET_VERSION` (SHA-256 of the declared calibration constants, labelled `observe.parameters/v2`; a safety-bypass note is part of the fingerprinted decision data) and a per-subject `state_commitment` chained through `predecessor_state_commitment`; both are replayable from the audit entry (`test_observe_invariants.py`). A sensor fault on one channel no longer discards the whole reading: when the cassette offers `mask_faults`, the core scores the remaining channels, reports the most severe of that result, WARNING and the tracked regime, and never writes the fault into the escalation policy (`test_fault_overlay.py`).

**When the behavioral (syndrome) engine runs is a named setting.** `PediatricCassette(engine_gate=...)` takes `"widened_provisional"` (the default, and the rule this repo has always run) or `"conservative_legacy"`. The default also runs the behavioral engine for a respiratory rate above 35 or a temperature above 38.5; **that widening is provisional, pending pediatrician sign-off.** `conservative_legacy` runs it only for oxygen below 92, or heart rate above 140 or below 90, which is what OBSERVE's own engine has done. An unknown name raises. A non-default choice is recorded under the cassette identity in every audit entry and so is part of the fingerprint (a default entry is byte-identical to before). Choose it where the cassette is built: `ObserveClinicalEngine(cassette=PediatricCassette(engine_gate="conservative_legacy"))` (`test_engine_gate_profile.py`).

### Execution guard (`execution_guard.py`)

Measured 2026-09-08: a hand-built `ExecutionContext` with public constructors was indistinguishable from an orchestrator-issued one, and a genuine context could be executed any number of times. Guard closes that:

- `ExecutionLedger`: append-only, hash-chained, in-memory or JSONL.
- `authorize_execution`: re-derives approval/context commitments, field-compares to issuance, refuses never-issued / altered / already-consumed.
- `guarded(func, ledger)` wraps so the check cannot be forgotten.
- **Does not stop a caller who invokes the raw callable.** That is the executor's contract.

Integrity ≠ authenticity: anyone in-process can recompute hashes. With a signer, forged JSONL appends fail (`LedgerAuthenticityError`). Whoever controls the ledger the executor consults controls "issued".

### Adapters (vocabulary translation at seams)

`gateway_admission_adapter` · `fortress_perceive_adapter` · `perceive_conservation_adapter` · `gsa815_observe_adapter` · `sentinel_perceive_adapter` · `gems_governance_adapter` · `herald_governance_adapter` · `approval_governance_adapter` · `tie_governance_adapter` · `orchestrator_ccc_adapter` · `conservation_gsa815_adapter` · `herald_ccc_adapter` · `cns_connector`

The HERALD, TIE and approval seams read their inputs by shape and do not import those repositories; their tests use local stand-in classes.

`approval_governance_adapter` has **no caller yet**: nothing in this repo or the rest of the stack feeds it records, so it does nothing until a caller is added. It was written for innovation_os approvals (that repo is retired) and is kept as a general seam for approval records, for example CCC decision records. It reads a record by shape and does not import its source. The rule that an approval with no named reviewer is not human review is built in.

Sibling checkout first, installed package second; tests skip when neither is present.

`governance_recurring_report` (via `OrchestratorCCCAdapter.recurring_problems()`) lists the recurring problems CCC has grouped from recorded decisions, most serious first, labelled from CCC's own ladder: anomaly, pattern, needs a human look (3+ independent occurrences, CCC's third-strike point), or mandate (set by a human). Read-only; CCC decides what counts as the same problem. Needs a CCC with `recurring_groups()` (CCC PR #26).

### Cassettes

`cassette.py`, `pediatric_cassette.py`, `industrial_cassette.py`, `installed_cassettes.py`. Domain packs, not a published Cassette SDK. `industrial_cassette.py` and `installed_cassettes.py` are not in `py-modules` in `pyproject.toml`, so an installed package does not include them.

## 3. What It Does NOT Do / Non-Goals

- Does **not** import α, ζ, β, δ, GSA-815, or sentinel_os on the orchestrator path.
- Does **not** own human identity or the authority to grant. It **provides** a signed role registry (`actor_registry.py`: grant, delegate, revoke, with every change signed by the actor making it), which the `production` profile requires the escalation desk to check at acknowledgement. Who holds each key, and proof that a key belongs to the person it names, stay with the deployer; `docs/KEY_CUSTODY.md` maps every key, who checks it and what its theft allows.
- Does **not** provide KMS/HSM as a service (optional signer if you pass a key).
- Does **not** ship a deployable SaaS. Library + demo (`demo_why.py`).
- Does **not** claim FDA-cleared clinical detection. `fda_510k_checklist.py` is a checklist, not a submission.
- Does **not** establish HIPAA, FDA, SOX or GDPR compliance. `compliance_exporters.py` reformats ledger entries into layouts modelled on those regimes; its timestamp reduction (date and hour kept) is **not** HIPAA Safe Harbor, and `overall_compliant` means only that both audit chains verify. No privacy, regulatory or legal review has happened, and the pediatric thresholds are provisional, not clinically validated.
- Does **not** carry the PhysioNet real-data result. That result (73% sensitivity and 10% specificity at threshold 0.7 on the PhysioNet/CinC Challenge 2019 training data, 500 adult ICU subjects: 45 septic, 455 non-septic) belongs to OBSERVE's separate adult `dynamics/` detector, not to this engine (`observe_consolidated.py`). It comes from one owner-run Colab run of `eval_physionet.py` on 2026-06-23, whose output was printed to the console and not saved; no commit SHA exists for the code that produced it. This repository has no PhysioNet code, data or results, so the result cannot be reproduced from here. Ledger DR-G7-006.
- Does **not** perform post-execution agent routing.

## 4. Brutally Honest Current Status & Gaps

From `CLAUDE_ARCHITECTURE_STATE.md` and `docs/audit/COMMERCIAL_RED_TEAM_2026-09-08.md` (still current on gaps; 90-day freeze lifted 2026-09-11 without superseding findings):

| Gap | Detail |
|---|---|
| Dual spine | Extracted α-ζ-β-δ is not the orchestrator. Two decision stories. |
| Advisory PERCEIVE default | Strict profile exists; default does not fail-closed on policy. |
| Pediatric misses | Known missed/late detections and sensor-fault gaps filed as **expected failures (xfail)** through `clinical_gaps.known_gap`; `test_detection_record.py` pins the exact set. Not a clinical product. |
| GEMS pin | `f7d40fc` (GEMS PR #13; was `f70da70` before GEMS main's history was rewritten). The adapter uses GEMS' `GovernanceValidator`. GEMS `bb4cf40` deleted the classes the adapter used before, so the old pin `273aeea` is no longer used. That commit is now on GEMS main (INSPECTED 2026-11-19), so the re-pin is done. |
| Key holder residual | Closure proven against external caller, file editor without the key, second process on shared ledger, restart. **Not** proven against the key holder, a callable invoked outside the orchestrator, or processes that do not share the file. With `custody_handoff.py` running, a rewrite by the key holder of a receipt already handed over is detected (`test_custody_handoff.py`); one not handed over yet is not. |
| Python version | A decision's fingerprint and state commitment can differ between Python 3.11 and 3.12: 3.12 changed how `sum()` adds floats, so the recorded entropy can differ in its last digit, and it is hashed unrounded. EXECUTED 2026-12-28 on 3,000 random single readings: 1,270 fingerprints differed between 3.11 and 3.12 and none between 3.12 and 3.13; risk score, regime and escalation matched on all three. When re-running a reading to compare fingerprints, use the same side of 3.12 as the original. Not fixed. |
| Untyped orchestrator output | Commercial audit: result is an untyped dict. |
| Actor registry / grant lifecycle | Provided (`actor_registry.py`, PR #110) and required by `production` for acknowledgements. Not provided: proof that a key belongs to the person it names, key rotation, multi-process writers. With HMAC keys the registry holds each signer's secret. |
| sentinel_os / GSA-815 | Never imported. Diagrams that show them as chain stages are conceptual. The one real link to sentinel_os is the optional `custody_handoff.py` job, over HTTP after the fact. |
| Optional stages | fortress-kernel is the only optional stage the orchestrator runs (opt-in `fortress_controller`). Gateway is not a stage the orchestrator runs or skips: a caller who wants admission calls `GatewayAdmissionAdapter` first (it must be given a Gateway that checks authority, or `allow_unverified_authority=True`, which accepts any well-formed authority and is what the two examples do), and the orchestrator checks the sealed admission the caller passes in (`context["gateway_admission"]`). GEMS validation and CCC recording are also caller-side steps through their adapters, not run by the orchestrator. A clone without extras is a shorter chain. |
| Root guard | `root_admission.RootAdmission` makes the kernel register a root only after a CNS roster approves that document (needs the `cns` extra). The two examples (`demo_why.py`, `vertical_slice.py`) build the kernel with this guard, so they need the `cns` extra and stop at the start, naming the install command, without it. Test fixtures for other components still build the kernel with `allow_unguarded_roots=True`. Every kernel this repository builds also passes `root_admission.refuse_all_evidence` as its evidence guard, because the kernel (since the pin moved to `22764a4`) refuses to start without one; this package adds no evidence itself, so the guard accepts none, and a deployer who wants evidence passes their own. The approval proof is process-local, so it does not stop hostile code in the same process or mean anything to another process. |

Reported (architecture state, not re-run): 610 passed / 5 skipped with all packs. That figure is out of date. EXECUTED 2026-11-17 at `b4f4c62`, Python 3.13, in a fresh environment with no sibling checkouts beside the repo: `pip install -r requirements.txt` (which is `pip install -e ".[test,chain,fortress]"`) then `pytest` gives 1,485 passed, 122 skipped, 5 expected failures (xfail) and none failed; every skip needs CNS. Re-run 2026-12-09 at `9106d3b` the same way, from a clone with no sibling checkouts beside it: 1,652 passed, 126 skipped, 5 expected failures (xfail) and none failed. On 2026-11-17, with `requirements-demo.txt` installed as well and `OBSERVE_PERCEIVE_REQUIRE_CNS=1`, which is how CI's `cns` job runs, 1,751 passed, none skipped, 5 expected failures. The five expected failures are the missed or late detections in the Pediatric misses row. The suite also passed on a clock 120 days ahead, lint was clean, and `demo_why.py`, `vertical_slice.py` and the CNS demo ran to the end. Two modules that a run on 2026-11-15 could not run (`test_gems_governance_adapter.py` and `test_herald_ccc_adapter.py`) pass here: 38 passed. Those errors came from a shared environment, not from this repo: the adapters look for a sibling checkout before the installed package, and `pytest.ini` puts the parent folder on the import path, so a checkout beside the repo is used in place of the pin, and that run also had a newer CCC installed than the one pinned here (REPORTED by that run). GitHub CI (Python 3.11 and 3.12) runs on each push to `main` and on pull requests: run 48410814065 on `61f4b19` (2026-12-09) passed all four jobs, with 1,652 passed, 115 skipped and 5 xfailed in job `test` and 1,973 passed, none skipped and 5 xfailed in job `cns` (counted from the job logs; every skip in job `test` names CNS). `pip install -e ".[test,chain,fortress]" && pytest`.

## 5. Core Invariants & Guarantees

- Fail-closed on conservation REJECT, unissued/altered/replayed execution contexts, PERCEIVE crash (guarded).
- Recomputation over trust for state commitments and ledger hashes.
- Actor self-report is not evidence for kernel judgment.
- Policy ≠ authorization.
- Single-use execution contexts **when the executor uses the guard**.
- Signed ledger/receipts/snapshots when a signer is configured (1.3.0).

## 6. Inputs, Outputs & Type Contracts

Duck-typed sentinel artifact with event time → orchestrator result dict + receipts. Important types: `GovernanceApproval`, `compute_state_commitment`, `ExecutionContext`, `ExecutionLedger`. See `governance_contracts.py` and `execution_guard.issuance_record()`.

`python demo_why.py`: one governed action + deliberate corruption. It runs the real root guard, so install the `cns` extra first (`pip install '.[cns]'`).

## 7. Stack Integration Topology

```text
                    ┌── Governance_Gateway (opt, extra `chain`; used by the caller-side
                    │     gateway_admission_adapter, not imported or called by the orchestrator)
                    ├── CCC + CCCb (opt, extra `chain`; caller-side recording)
                    ├── GEMS @f7d40fc (opt; pinned, see pyproject)
                    ├── fortress-kernel (opt, extra `fortress`)
                    └── CNS v5.0.0 (opt, extra `cns`; root admission and `production` need it)
observe-perceive ───┤
                    ├── Conservation_Kernel @2fb3f3e   HARD
                    ├── observe_consolidated + perceive_consolidated  (in-tree)
                    └── execution_guard ledger (JSONL)
                         │
                         ✗ does not import α ζ β δ sentinel_os GSA-815
```

Reports: `docs/closure/ARCHITECTURE_CLOSURE_REPORT.md`, `GOVERNANCE_BYPASS_REPORT.md`, `docs/audit/COMMERCIAL_RED_TEAM_2026-09-08.md`.

## Which path is authoritative

`GovernanceOrchestrator` is the orchestrator path. It is the only one that decides whether a consequential action runs, and the protected setup is its `strict` profile. In order: OBSERVE's assessment of the reading (first, in every profile, since the change the CHANGELOG records as "OBSERVE now runs first"), request and source-time checks, PERCEIVE, optional containment, Conservation Kernel verification (a root is registered only if the kernel's root guard allows it; with `RootAdmission` as that guard, a CNS roster must approve it), execution approval, the scope check, the executor behind `execution_guard`, and the audit-chain link.

The CNS pipeline below is not on that path. Nothing in the orchestrator calls it. It is an optional extra check for a caller who wants gates from several libraries combined under CNS, and it neither replaces nor substitutes for the orchestrator's guard.

**The `production` profile** (`GovernanceOrchestrator(profile="production", ...)`) is strict plus a startup proof, and it refuses to start if the proof fails: CNS at v4.0.0 or later; the kernel's root guard is the very `RootAdmission` given to the orchestrator (identity, not a similar callable); a canary request the roster must refuse is refused and registers nothing; signed, durable receipts and execution ledger; an `EscalationDesk` (a valid notification policy, a key for every responder, a signed durable ticket log); an OBSERVE engine; registered source keys. It cannot prove that a scheduler calls `sweep()`. See `docs/race/GOVERNED_EXECUTION_PROFILE.md` and `docs/race/HUMAN_ESCALATION_AND_RECEIPT_MODEL.md`.

What `strict` guarantees: a kernel with a root guard, an executor guarded for the orchestrator's own ledger (an executor cannot declare itself guarded), and the guard switched on. What it does not: a caller who invokes the raw action function directly bypasses everything. OBSERVE runs before PERCEIVE (corrected 2026-11-17; this sentence used to say it runs after the action). In `strict` and `production` an OBSERVE crash, or a reading it cannot assess or that no engine assessed, refuses the request before the action. A WARNING or CRITICAL reading does not by itself stop the action: it is recorded and, where an escalation desk is configured, a person is told. Without an escalation desk no one is told: in `advisory` the reading is detected and flagged, the action runs, and the record has no notification field. `strict` and `production` both refuse to start without a desk and a running sweep runner bound to that same desk, so a page nobody answers moves to the next tier and someone is told if the sweeping stops (`strict` since the change that closed Task A; `test_production_profile.py` INSPECTED and run). (INSPECTED in `governance_orchestrator.py`, `_observe_first` and `_observe_problems`; `test_observe_first.py` passed). In `advisory` an OBSERVE crash is recorded, a person is told and the request goes on. If the action runs and its receipt then fails to append, the action has happened and a person is alerted; nothing is undone.

## Governed decision across libraries (optional)

`cns_governed_decision.py` takes the verdicts of gates from separate libraries and turns them into one decision. You give it two lists of gates. The first list (ALPHA) is judged before your work function runs, and if any of them refuses, the work is never called. The second list (OMEGA) is judged on what the work returned, and if any of them refuses, the result is withheld. Every verdict goes through `cns.gate.resolve`, and the answer is a `GovernedDecision`: the outcome (`pass`, `retry` or `terminal_breach`), every verdict, which gates were not evaluated and why, whether the work ran, and a digest of the record.

What it is not. It is a verdict-combining layer. It does not replace `GovernanceOrchestrator`, which stays hard-wired and unchanged, and it does not read the orchestrator's ledger or receipts. It only works with libraries that ship a CNS connector (a class that satisfies `cns.gate.Gate`). It makes no gate's judgment better: a library's PASS is "no objection", and the layer says nothing about whether the result is correct.

What it needs. CNS, a public package on GitHub (installed here with no credentials on 2026-11-17, EXECUTED; this sentence used to say private), through the optional extra `cns` (pinned to the tag v5.0.0; `DecisionGuard`, which root admission needs, arrived in v2.2.0, and the strict binding it also needs in v2.3.0; `requirements-demo.txt` pins the same tag and installs the other libraries without their `[cns]` extras: three of them pin an older CNS at those commits, which conflicts, and CCC's pins the same tag). This repository imports CNS only when a pipeline is built or run. Without CNS, everything else here works as before and building a pipeline raises `CnsNotInstalled` with the install command. No runtime dependency was added.

Run the demo. It builds one pipeline from the real CNS gates of four libraries (governance_gateway and ccc before the work; dit and conservation_kernel on the result) and a stub work function, then runs eleven scenarios and prints every verdict, whether the work ran, and the final decision:

```text
python -m venv .venv-demo && . .venv-demo/bin/activate
pip install -r requirements-demo.txt
PYTHONPATH=. python examples/cns_governed_decision_demo.py
```

`requirements-demo.txt` installs each library at the commit that carries its connector, pinned to exact commits (CNS to the tag v5.0.0). A recorded run is in `docs/CNS_GOVERNED_DECISION_DEMO.md`. The tests are in `test_cns_governed_decision_demo.py` and skip cleanly, with a reason, where CNS or a library is missing. CI's `cns` job installs `requirements-demo.txt` and sets `OBSERVE_PERCEIVE_REQUIRE_CNS=1`, which turns each of those skips into a failure.

Limits of the demo. The work is a stub, not a model. Two scenarios (a required library is missing) are simulated by leaving a slot empty; nothing stands in for the missing gate. The digests are tamper-evidence, not tamper-proofing: someone who rebuilds a verdict with a recomputed digest is not caught by the digest alone, and the demo shows that too.

The rules the layer enforces, each with tests that fail without it (`test_cns_governed_decision.py`):

| Rule | What the layer does |
|---|---|
| R1 order | ALPHA gates are judged before the work. The work is called only if every ALPHA verdict is PASS. |
| R2 fail closed | A gate that raises, returns something that is not a well-formed `GateResult`, or is missing while required becomes a TERMINAL_BREACH. Never a pass, never a crash. A missing required OMEGA gate refuses the run before the work starts. |
| R3 placement | A gate's declared position must match the slot it sits in. A mismatch refuses the whole run before any gate or the work runs. A position is never relabelled. |
| R4 precedence | All verdicts, the layer's own included, resolve through `cns.gate.resolve`: any TERMINAL_BREACH wins, then any RETRY, and PASS only when nothing objected. |
| R5 short-circuit | After the first TERMINAL_BREACH on an end, later gates on that end are not asked and are listed as not evaluated. A RETRY does not stop evaluation. |
| R6 omega | OMEGA gates run only after every ALPHA gate passed and the work returned. A work function that raises is a TERMINAL_BREACH with `work_error` set. The result is returned only when the outcome is PASS. |
| R7 binding | By default a verdict must record what it judged (a subject and a digest of it). An unbound verdict is refused even when it passes. |

Two further rules are bookkeeping and packaging: duplicate gate names raise `ValueError` and the record says what was judged and why (R8), and CNS is imported lazily with no new runtime dependency (R9).

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE). Copyright 2026 William N. King.
