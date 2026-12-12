# Findings from the 2026-12-08 session (v1)

Facts only. Each fact is tagged: checked (confirmed in the repo or file), inspected (read, not run), or note only (from a pasted note, not re-checked). Source: a working session of William N. King with Claude. Nothing here is a plan or a recommendation.

Repo state when written: main at fad8a80. The facts below were first checked at 9106d3b; the two repo facts were rechecked on fad8a80.

- Three pasted notes were compared on 2026-12-08: the CSA skeleton, the neutral-named skeleton, and the compact engine.
- A style archive, a safety gate and parent controls appear in the pasted skeleton. A search of this repo for those terms found no match. (checked on fad8a80)
- The neutral-named skeleton renamed a ledger field, and the ledger check then failed. (checked against the pasted text)
- The compact engine paste had stripped indexes such as values[0]. They were treated as paste artifacts, not repo bugs. (inspected)
- observe_consolidated.py is 2,282 lines. (checked on fad8a80)
