"""custody_handoff.py -- hand each settled decision to an outside custodian (sentinel_os), one way.

The receipt log here is signed with this deployment's own key, so whoever holds that key can rewrite it. This module
gives each receipt's digest, with what the downstream system says happened, to a ledger someone else can run. A later
rewrite then disagrees with what was handed over (`tools/compare_action_log.py` in sentinel_os makes that comparison).

ONE WAY, AND NEVER IN THE PATH OF A DECISION

It is a separate process on a schedule, like the reconciler. It reads the receipt log and the effect log and writes
neither. The orchestrator does not import it, does not wait for it and does not know it exists. If the custodian is
down, decisions go on and the records wait in an outbox file until it is back.

WHAT IS SENT

A case is built once a receipt is older than `--settle-after`, so the downstream system has had time to log the
effect. It holds what the ruling allowed, this gate's own account (stamped `attested`), and what the effect log shows
(stamped `verified`, or `estimated` for a count or an absence, with how it was derived).

No artifact text, name, reading, id or reason leaves. Artifact and effect digests are replaced by keyed digests,
because a plain digest of a short text ("escalate P001") can be confirmed by guessing it. The receipt's own hashes are
sent as they are: each covers a random attempt id and the times, so there is nothing to guess.

WHAT IT DOES NOT PROVE

* That the effect log is independent. It must come from a source the gate cannot write to, as for the reconciler. If
  it does not, the custodian stores an unverified claim stamped as verified.
* That a receipt was true when it was handed over, or anything about a receipt not handed over yet.
* Anything about an effect with no slip and no refusal to match it, or one that appears after the case was sent. The
  reconciler reports both; keep it running.

RUNNING IT

  python -m custody_handoff run --receipts PATH --effects PATH --outbox PATH --url URL --settle-after S
                                --clock-skew S --max-wait S --key-env VAR --key-id ID --digest-key-env VAR
                                --api-key-env VAR

One pass: ask about what was sent before, build what has settled, send what is waiting. Prints one JSON line per alarm
and a summary line, then exits:

  0  nothing needs a person (records may be waiting for a custodian that is down; the summary says how many)
  2  something does: a log that does not verify or changed under what was handed over, an effect log that is missing
     or malformed, a record the custodian refused, or one that has waited longer than `--max-wait`
  3  misconfigured: an argument or a key is missing or invalid

Every step is safe to repeat. A case is stored before it is first sent and resent byte for byte, and the custodian
keeps one decision per case id, so a crash or a lost reply at any point neither loses nor doubles a record. Use one
outbox per receipt log.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from governance_record import ReceiptLog
from reconciler import ReconciliationRefused, _epoch, _non_negative, _read_effects

__all__ = ["DOMAIN", "HandoffRefused", "Outbox", "build_case", "deliver", "main", "stage"]

DOMAIN = "governed_action"
SOURCE = "observe-perceive:receipt_log"
EFFECT_SOURCE = "downstream:effect_log"
#: The two results in which the action was approved and attempted. In every other one it must not have happened.
APPROVED = {"APPROVED_AND_EXECUTED": "applied", "EXECUTION_FAILED": "none"}
#: A case lists at most this many effects one by one; the count always covers all of them.
MAX_EFFECTS_LISTED = 20
BATCH = 200
_WORD = re.compile(r"[A-Za-z_]{1,40}\Z")


class HandoffRefused(ValueError):
    """The inputs cannot support a handoff. The message says why."""


# ---- building a case -------------------------------------------------------------------------------------------------

def _word(value: Any) -> Optional[str]:
    """A status or stage name. Anything else could carry free text, so it is not passed on."""
    return None if value is None else value if isinstance(value, str) and _WORD.match(value) else "unrecognised"


def _keyed(key: bytes, kind: str, value: Any) -> Optional[str]:
    return None if value is None else hmac.new(key, f"{kind}\0{value}".encode("utf-8"), hashlib.sha256).hexdigest()


def _execution_id(record: Mapping[str, Any]) -> Optional[str]:
    return (record.get("execution_context") or {}).get("execution_id")


def _artifact_hash(record: Mapping[str, Any]) -> Optional[str]:
    return ((record.get("execution_context") or {}).get("artifact_hash")
            or (record.get("governance_request") or {}).get("artifact_hash"))


def approved_ids(entries: Sequence[Mapping[str, Any]]) -> set:
    return {_execution_id(e["record"]) for e in entries if e["record"].get("status") in APPROVED} - {None}


def _effects_of(record: Mapping[str, Any], decided_at: float, effects: Sequence[Mapping[str, Any]], approved: set, *,
                settle_s: float, skew_s: float) -> List[Mapping[str, Any]]:
    """The effect-log entries that belong to this decision.

    An approved action owns the entries carrying its slip. A refused one should own none: it is charged with an entry
    that carries its slip, or that acts on the same artifact around the same time with no slip at all. An entry with
    a slip nobody knows is left to the reconciler: it may belong to an action still running.
    """
    slip, artifact = _execution_id(record), _artifact_hash(record)
    if record.get("status") in APPROVED:
        return [e for e in effects if slip is not None and e.get("execution_id") == slip]
    return [e for e in effects if e.get("execution_id") not in approved and (
        (slip is not None and e.get("execution_id") == slip)
        or (artifact is not None and e.get("execution_id") is None and e.get("artifact_hash") == artifact
            and decided_at - skew_s <= _epoch(e["at"], "effect time") <= decided_at + settle_s + skew_s))]


def build_case(sequence: int, entry: Mapping[str, Any], effects: Sequence[Mapping[str, Any]], approved: set, *, now: float,
               settle_s: float, skew_s: float, digest_key: bytes) -> Dict[str, Any]:
    """One receipt and the effect log as one submission for sentinel_os's `governed_action` rule pack.

    `sequence` is the receipt's place in the verified log. The receipt's own `sequence` and `status` are labels its
    hash does not cover, so neither is used.
    """
    receipt, record = entry["receipt"], entry["record"]
    status, receipt_hash = record.get("status"), receipt["hash"]
    decided_at = _epoch(receipt["written_at"], "receipt time")
    found = _effects_of(record, decided_at, effects, approved, settle_s=settle_s, skew_s=skew_s)
    case_id = f"observe-perceive.{receipt_hash}"
    acted_on = _keyed(digest_key, "artifact", _artifact_hash(record))

    if status in APPROVED:
        requested: Dict[str, Any] = {"effect": "applied", "acted_on": acted_on, "effect_count": 1, "report_agrees": True}
    else:
        requested = {"effect": "none", "effect_count": 0, "report_agrees": True}
    claimed = APPROVED.get(status, "none")
    report = {"effect": claimed, "effect_count": 1 if claimed == "applied" else 0}
    if claimed == "applied":
        report["acted_on"] = acted_on

    def event(name: str, kind: str, at: float, provenance: str, source: str, fields: Dict[str, Any],
              detail: Dict[str, Any], method: Optional[str] = None) -> Dict[str, Any]:
        out = {"event_id": f"{case_id}.{name}", "episode_id": case_id, "domain": DOMAIN, "kind": kind,
               "occurred_at": at, "observed_at": now, "source": source, "provenance": provenance, "fields": fields,
               "detail": detail}
        return out if method is None else {**out, "method": method}

    events = [event("decision", "decision_recorded", decided_at, "attested", SOURCE, report, {
        "status": _word(status), "refused_by": _word(record.get("refused_by")),
        "contract_version": (record.get("handoff") or {}).get("contract_version"),
        "receipt": {"sequence": sequence, "receipt_hash": receipt_hash, "previous": receipt["previous"],
                    "record_hash": receipt["record_hash"], "written_at": receipt["written_at"]}})]

    on = [_keyed(digest_key, "artifact", e.get("artifact_hash")) for e in found]
    for n, effect in enumerate(found[:MAX_EFFECTS_LISTED]):
        events.append(event(f"effect.{n}", "effect_observed", _epoch(effect["at"], "effect time"), "verified", EFFECT_SOURCE,
                            {"effect": "applied"},
                            {"effect_digest": _keyed(digest_key, "effect", effect["effect_id"]), "acted_on": on[n],
                             "carries_a_slip": effect.get("execution_id") is not None}))
    if found:
        # The one that differs, if any does, so a correct entry cannot hide a wrong one.
        n = next((i for i, a in enumerate(on) if a != acted_on), 0)
        events.append(event("target", "effect_target_observed", _epoch(found[n]["at"], "effect time"), "verified",
                            EFFECT_SOURCE, {"acted_on": on[n]}, {}))

    agrees = report["effect"] == ("applied" if found else "none") and report["effect_count"] == len(found) and (
        not found or all(a == acted_on for a in on))
    derived: Dict[str, Any] = {"effect_count": len(found), "report_agrees": agrees}
    if not found:
        derived["effect"] = "none"
    reasons = _reasons(status, found, on, acted_on)
    events.append(event("check", "effect_log_checked", now, "estimated", SOURCE, derived, {"findings": reasons},
                        f"effect log entries matched to this decision, read at least {settle_s:g} s after it"))
    return {"episode_id": case_id, "requested": requested, "events": events, "outcome_reasons": reasons}


def _reasons(status: Any, found: Sequence[Any], on: Sequence[Any], acted_on: Any) -> List[str]:
    """Why what happened is not what was allowed, in fixed sentences. Empty when it is."""
    if status not in APPROVED:
        return ["The action was refused, but the effect log shows that it happened."] if found else []
    if not found:
        return ["The action was approved and reported as failed, and the effect log shows no effect."
                if status == "EXECUTION_FAILED"
                else "The action was approved and reported as done, but the effect log shows no effect."]
    reasons = []
    if any(a != acted_on for a in on):
        reasons.append("The effect is on something other than what was approved.")
    if len(found) > 1:
        reasons.append(f"One approval was used for {len(found)} effects.")
    if status == "EXECUTION_FAILED":
        reasons.append("The action was reported as failed, but the effect log shows that it happened.")
    return reasons


# ---- the outbox ------------------------------------------------------------------------------------------------------

class Outbox:
    """What has been built, sent and confirmed, in one SQLite file only its owner can read.

    `state` is waiting (not accepted by the custodian yet), submitted (accepted, not yet confirmed as stored) or
    recorded (the custodian says it is stored). `payload` is fixed when the row is written.
    """

    def __init__(self, path) -> None:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        os.close(os.open(path, flags, 0o600))
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.execute("PRAGMA synchronous = FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS handoff (
            sequence     INTEGER PRIMARY KEY,
            receipt_hash TEXT NOT NULL UNIQUE,
            case_id      TEXT NOT NULL UNIQUE,
            payload      TEXT NOT NULL,
            staged_at    REAL NOT NULL,
            state        TEXT NOT NULL CHECK (state IN ('waiting', 'submitted', 'recorded')))""")

    def close(self) -> None:
        self.db.close()

    def handed(self) -> Dict[int, str]:
        return dict(self.db.execute("SELECT sequence, receipt_hash FROM handoff"))

    def add(self, sequence: int, case: Mapping[str, Any], receipt_hash: str, now: float) -> None:
        # Another run may have built it first; the first one stands, because it may already have been sent.
        self.db.execute("INSERT OR IGNORE INTO handoff VALUES (?, ?, ?, ?, ?, 'waiting')",
                        (sequence, receipt_hash, case["episode_id"], json.dumps(case, sort_keys=True), now))

    def in_state(self, state: str, limit: int) -> List[Tuple[int, str, str]]:
        return list(self.db.execute(
            "SELECT sequence, case_id, payload FROM handoff WHERE state = ? ORDER BY sequence LIMIT ?", (state, limit)))

    def mark(self, sequence: int, state: str) -> None:
        self.db.execute("UPDATE handoff SET state = ? WHERE sequence = ? AND state <> 'recorded'", (state, sequence))

    def counts(self) -> Dict[str, int]:
        found = dict(self.db.execute("SELECT state, COUNT(*) FROM handoff GROUP BY state"))
        return {s: found.get(s, 0) for s in ("waiting", "submitted", "recorded")}

    def overdue(self, before: float) -> int:
        return self.db.execute("SELECT COUNT(*) FROM handoff WHERE state <> 'recorded' AND staged_at < ?",
                               (before,)).fetchone()[0]


def stage(outbox: Outbox, entries: Sequence[Mapping[str, Any]], effects: Sequence[Mapping[str, Any]], *, now: float,
          settle_s: float, skew_s: float, digest_key: bytes) -> int:
    """Build a case for every settled receipt not in the outbox. Returns how many were added."""
    handed = outbox.handed()
    for sequence, receipt_hash in sorted(handed.items()):
        if sequence >= len(entries):
            raise HandoffRefused(f"receipt {sequence} was handed over and is no longer in the log")
        if entries[sequence]["receipt"]["hash"] != receipt_hash:
            raise HandoffRefused(f"receipt {sequence} is not the one that was handed over: the log was rewritten")
    seen = set()
    for n, effect in enumerate(effects, 1):
        if not isinstance(effect, dict) or not effect.get("effect_id"):
            raise HandoffRefused(f"effect {n} has no effect_id")
        if effect["effect_id"] in seen:
            raise HandoffRefused(f"effect {n} repeats an effect_id")
        if effect.get("execution_id") is not None and not effect.get("artifact_hash"):
            raise HandoffRefused(f"effect {n} names a slip but not what it acted on (artifact_hash)")
        seen.add(effect["effect_id"])
        _epoch(effect.get("at"), f"effect {n} time")
    approved, added = approved_ids(entries), 0
    for sequence, entry in enumerate(entries):
        if sequence in handed or _epoch(entry["receipt"]["written_at"], "receipt time") + settle_s > now:
            continue
        outbox.add(sequence, build_case(sequence, entry, effects, approved, now=now, settle_s=settle_s, skew_s=skew_s,
                                        digest_key=digest_key), entry["receipt"]["hash"], now)
        added += 1
    return added


# ---- sending ---------------------------------------------------------------------------------------------------------

@dataclass
class Delivery:
    accepted: int = 0
    confirmed: int = 0
    unavailable: Optional[str] = None                     # why sending stopped early; the rest waits
    refused: List[Dict[str, Any]] = field(default_factory=list)


#: (method, path, body) -> (HTTP status, parsed body). Raises OSError when the custodian cannot be reached.
Transport = Callable[[str, str, Optional[str]], Tuple[int, Any]]


def _busy(status: int) -> bool:
    return status == 429 or status >= 500


def deliver(outbox: Outbox, call: Transport, *, batch: int = BATCH) -> Delivery:
    """Confirm what was sent, then send what is waiting. Stops at the first sign that the custodian is unavailable."""
    out = Delivery()
    try:
        for sequence, case_id, _ in outbox.in_state("submitted", batch):
            status, body = call("GET", f"/job/{urllib.parse.quote(case_id)}", None)
            if _busy(status):
                out.unavailable = f"HTTP {status}"
                return out
            if status == 404:
                outbox.mark(sequence, "waiting")          # its queue forgot the job: send it again, same bytes
                continue
            state = body.get("status") if isinstance(body, dict) else None
            if status != 200 or state == "dead":
                out.refused.append({"sequence": sequence, "case_id": case_id,
                                    "detail": "not stored" if state == "dead" else f"HTTP {status}"})
            elif state == "done":
                outbox.mark(sequence, "recorded")
                out.confirmed += 1
        for sequence, case_id, payload in outbox.in_state("waiting", batch):
            status, _ = call("POST", "/submit-decision", payload)
            if _busy(status):
                out.unavailable = f"HTTP {status}"
                return out
            if status == 202:
                outbox.mark(sequence, "submitted")
                out.accepted += 1
                continue
            out.refused.append({"sequence": sequence, "case_id": case_id, "detail": f"HTTP {status}"})
            if status in (401, 403):
                return out                                # the key is wrong for all of them
    except OSError as exc:
        out.unavailable = type(exc).__name__
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):          # the API key must not follow a redirect to another host
        return None


def http_transport(url: str, api_key: str, *, timeout_s: float = 10.0) -> Transport:
    parts = urllib.parse.urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise HandoffRefused("the custodian's address must use https (http only on this machine)")
    if not parts.hostname or parts.username or parts.query or parts.fragment:
        raise HandoffRefused("the custodian's address must be a plain host and path")
    opener = urllib.request.build_opener(_NoRedirect)
    base = url.rstrip("/")

    def call(method: str, path: str, body: Optional[str]) -> Tuple[int, Any]:
        request = urllib.request.Request(base + path, method=method, data=None if body is None else body.encode("utf-8"),
                                         headers={"Content-Type": "application/json", "X-API-Key": api_key})
        try:
            with opener.open(request, timeout=timeout_s) as reply:
                status, raw = reply.status, reply.read(1_000_000)
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, b""
            exc.close()
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            return status, None

    return call


# ---- running it on a schedule ----------------------------------------------------------------------------------------

def _read_receipts(path: str, signer) -> List[Dict[str, Any]]:
    """Every receipt, chain and signatures checked. A line still being written is given a moment to finish."""
    if not os.path.exists(path):
        raise HandoffRefused("there is no receipt log at that path")
    for attempt in range(3):
        try:
            return ReceiptLog(path, signer=signer).entries
        except json.JSONDecodeError:
            if attempt == 2:
                raise
            time.sleep(0.2)
    raise AssertionError("unreachable")


def _arguments(argv: Optional[list]):
    import argparse
    parser = argparse.ArgumentParser(prog="python -m custody_handoff",
                                     description="Hand settled decisions to an outside custodian.")
    run = parser.add_subparsers(dest="command", required=True).add_parser("run")
    for name, text in (("--receipts", "the signed receipt log"), ("--effects", "the downstream system's effect log"),
                       ("--outbox", "this handoff's own state file; one per receipt log"),
                       ("--url", "the custodian's address"), ("--key-env", "environment variable with the receipt key"),
                       ("--key-id", "the receipt key's id"),
                       ("--digest-key-env", "environment variable with the key for the digests that are sent"),
                       ("--api-key-env", "environment variable with the custodian's API key")):
        run.add_argument(name, required=True, help=text)
    for name in ("--settle-after", "--clock-skew", "--max-wait"):
        run.add_argument(name, type=float, required=True, help="seconds; there is no default")
    return parser.parse_args(argv)


def main(argv: Optional[list] = None, *, now: Optional[datetime] = None, transport: Optional[Transport] = None) -> int:
    args = _arguments(argv)
    secrets = {name: os.environ.get(name, "") for name in (args.key_env, args.digest_key_env, args.api_key_env)}
    empty = [name for name, value in secrets.items() if not value.strip()]
    if empty:
        print(f"MISCONFIGURED: environment variable {', '.join(empty)} is empty or unset", file=sys.stderr)
        return 3
    from conservation_kernel import HmacSigner
    try:
        signer = HmacSigner(secrets[args.key_env].encode("utf-8"), key_id=args.key_id)
        digest_key = secrets[args.digest_key_env].encode("utf-8")
        if len(digest_key) < 32 or secrets[args.digest_key_env] == secrets[args.key_env]:
            raise HandoffRefused("the digest key needs at least 32 bytes and must not be the receipt key")
        settle_s, skew_s, max_wait_s = (_non_negative(getattr(args, name), name)
                                        for name in ("settle_after", "clock_skew", "max_wait"))
        call = transport or http_transport(args.url, secrets[args.api_key_env])
        outbox = Outbox(args.outbox)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"MISCONFIGURED: {exc}", file=sys.stderr)
        return 3

    at = (now or datetime.now().astimezone()).timestamp()
    alarms: List[Dict[str, Any]] = []
    staged = 0
    try:
        try:
            # Effects first: an effect is then never read later than the receipts that explain it.
            effects = _read_effects(args.effects)
            entries = _read_receipts(args.receipts, signer)
            staged = stage(outbox, entries, effects, now=at, settle_s=settle_s, skew_s=skew_s, digest_key=digest_key)
        except FileNotFoundError:
            alarms.append({"alarm": "effect_log_missing", "detail": "what happened cannot be seen; nothing new was built"})
        except (HandoffRefused, ReconciliationRefused) as exc:
            alarms.append({"alarm": "refused", "detail": str(exc)})
        except Exception as exc:  # noqa: BLE001 - a log that cannot be read or verified is an alarm, not a crash
            alarms.append({"alarm": "log_unreadable", "detail": type(exc).__name__})

        # Sent even after an alarm above: what was built before a log was rewritten is the evidence that it was.
        sent = deliver(outbox, call)
        alarms.extend({"alarm": "not_accepted", **r} for r in sent.refused)
        overdue = outbox.overdue(at - max_wait_s)
        if overdue:
            alarms.append({"alarm": "waiting_too_long", "records": overdue})
        for alarm in alarms:
            print(json.dumps(alarm, sort_keys=True))
        print(json.dumps({"summary": {"built": staged, "accepted": sent.accepted, "confirmed": sent.confirmed,
                                      "custodian_unavailable": sent.unavailable, **outbox.counts()}}, sort_keys=True))
    finally:
        outbox.close()
    return 2 if alarms else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
