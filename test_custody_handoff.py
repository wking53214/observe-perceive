"""`python -m custody_handoff run`: settled decisions handed to an outside custodian, one way."""
import json
import os
import stat
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from conftest import ChainArtifact, run_chain
from conservation_kernel import HmacSigner
from custody_handoff import HandoffRefused, Outbox, approved_ids, build_case, http_transport, main
from execution_guard import ExecutionLedger
from governance_orchestrator import GovernanceOrchestrator
from governance_record import ReceiptLog
from observe_consolidated import ObserveClinicalEngine

SECRET = "handoff-test-receipt-key-0123456789abcdef"
DIGEST_SECRET = "handoff-test-digest-key-0123456789abcdef"
SIGNER = HmacSigner(SECRET.encode(), key_id="receipts")
SETTLE = 60


class Custodian:
    """Stands in for sentinel_os's two endpoints: keeps one payload per case id and answers as its queue does."""

    def __init__(self):
        self.held, self.status, self.down, self.posts, self.reply = {}, {}, False, [], 202

    def __call__(self, method, path, body):
        if self.down:
            raise ConnectionRefusedError()
        if method == "GET":
            case_id = path.rsplit("/", 1)[1]
            return (200, {"status": self.status[case_id]}) if case_id in self.status else (404, None)
        self.posts.append(body)
        if self.reply != 202:
            return self.reply, None
        case = json.loads(body)
        if self.held.setdefault(case["episode_id"], body) != body:
            return 409, None
        self.status.setdefault(case["episode_id"], "done")
        return 202, {}


@pytest.fixture
def site(tmp_path, perceive, kernel, monkeypatch):
    monkeypatch.setenv("H_KEY", SECRET)
    monkeypatch.setenv("H_DIGEST", DIGEST_SECRET)
    monkeypatch.setenv("H_API", "test-api-key")
    receipts, effects = tmp_path / "receipts.jsonl", tmp_path / "effects.jsonl"
    effects.write_text("")
    orch = GovernanceOrchestrator(perceive, kernel, ObserveClinicalEngine(), receipts=ReceiptLog(receipts, signer=SIGNER),
                                  execution_ledger=ExecutionLedger(tmp_path / "ledger.jsonl"))

    def effect(effect_id, execution_id, artifact_hash, at=None):
        with effects.open("a") as fh:
            fh.write(json.dumps({"effect_id": effect_id, "execution_id": execution_id, "artifact_hash": artifact_hash,
                                 "at": (at or datetime.now(timezone.utc)).isoformat()}) + "\n")

    def act(name, *, log=1, acted_on=None, content="escalate P001", **kw):
        result, _ = run_chain(orch, name, vitals=False, artifact=ChainArtifact(name, content=content), **kw)
        ctx = result.get("execution_context")
        for n in range(log):
            effect(f"{name}-{n}", ctx.execution_id, acted_on or ctx.artifact_hash)
        return result

    return SimpleNamespace(tmp=tmp_path, receipts=receipts, effects=effects, outbox=tmp_path / "outbox.sqlite",
                           effect=effect, act=act, custodian=Custodian())


def refuse(ctx):
    raise OSError("valve did not answer")


def args(site, **override):
    parts = {"--receipts": site.receipts, "--effects": site.effects, "--outbox": site.outbox, "--url": "https://custodian.test",
             "--settle-after": SETTLE, "--clock-skew": 5, "--max-wait": 3600, "--key-env": "H_KEY", "--key-id": "receipts",
             "--digest-key-env": "H_DIGEST", "--api-key-env": "H_API"}
    parts.update(override)
    return ["run"] + [str(x) for kv in parts.items() for x in kv]


def run(site, capsys, after=SETTLE + 1, **override):
    capsys.readouterr()
    code = main(args(site, **override), now=datetime.now(timezone.utc) + timedelta(seconds=after), transport=site.custodian)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return code, [x for x in lines if "alarm" in x], lines[-1].get("summary")


def cases(site):
    return [json.loads(body) for body in site.custodian.held.values()]


def observed(case):
    """What sentinel_os folds the events into: verified and estimated fields, in time order."""
    out = {}
    for e in sorted(case["events"], key=lambda e: (e["occurred_at"], e["event_id"])):
        if e["provenance"] != "attested":
            out.update(e["fields"])
    return out


def differs(case):
    actual = observed(case)
    return sorted(k for k, v in case["requested"].items() if actual.get(k) != v)


# ---- what a case says ------------------------------------------------------------------------------------------------

def test_an_approved_action_that_happened_once_matches(site, capsys):
    site.act("a")
    assert run(site, capsys)[0] == 0
    [case] = cases(site)
    assert differs(case) == [] and case["outcome_reasons"] == []
    assert {e["provenance"] for e in case["events"]} == {"attested", "verified", "estimated"}
    assert all(e.get("method") for e in case["events"] if e["provenance"] == "estimated")


@pytest.mark.parametrize("how,expected", [
    (dict(log=0), ["acted_on", "effect", "effect_count", "report_agrees"]),                 # claimed, never happened
    (dict(log=2), ["effect_count", "report_agrees"]),                                       # one approval, two effects
    (dict(acted_on="0" * 64), ["acted_on", "report_agrees"]),                               # something else was acted on
    (dict(func=refuse), ["report_agrees"]),                                                 # "failed", but it happened
    (dict(func=refuse, log=0), ["acted_on", "effect", "effect_count"]),                     # failed, and it did not
])
def test_an_approved_action_that_went_otherwise_says_how_and_why(site, capsys, how, expected):
    site.act("a", **how)
    run(site, capsys)
    [case] = cases(site)
    assert differs(case) == expected
    assert case["outcome_reasons"] and all(len(r.split()) >= 3 for r in case["outcome_reasons"])


def test_a_wrong_target_is_not_hidden_by_a_right_one(site, capsys):
    result = site.act("a")
    site.effect("other", result["execution_context"].execution_id, "0" * 64, at=datetime.now(timezone.utc) - timedelta(seconds=9))
    run(site, capsys)
    assert "acted_on" in differs(cases(site)[0])


def test_a_refused_action_with_no_effect_matches_and_one_that_happened_anyway_does_not(site, capsys):
    refused = site.act("r", log=0, context={"gateway_scope": "READ_ONLY"})
    assert refused["status"] == "REJECTED"
    run(site, capsys)
    assert differs(cases(site)[0]) == []
    again = site.act("r2", log=0, content="open valve 7", context={"gateway_scope": "READ_ONLY"})
    site.effect("bypass", None, again["governance_request"].artifact_hash)
    run(site, capsys)
    assert differs(cases(site)[1]) == ["effect", "effect_count", "report_agrees"]


def test_a_refusal_is_not_charged_with_an_approved_or_unknown_or_older_effect_on_the_same_artifact(site, capsys):
    site.act("ok")                                                                          # same content, approved
    refused = site.act("r", log=0, context={"gateway_scope": "READ_ONLY"})
    same = refused["governance_request"].artifact_hash
    site.effect("still-running", "exec-not-receipted-yet", same)
    site.effect("yesterday", None, same, at=datetime.now(timezone.utc) - timedelta(days=1))
    run(site, capsys)
    assert [differs(c) for c in cases(site)] == [[], []]


def test_nothing_readable_or_guessable_leaves(site, capsys):
    result = site.act("patient-P001", content="escalate P001")
    site.act("patient-P002", content="escalate P002", func=refuse)
    run(site, capsys)
    sent = "".join(site.custodian.posts)
    ctx = result["execution_context"]
    for secret in ("P001", "P002", "escalate", "valve", ctx.artifact_hash, ctx.execution_id, SECRET, DIGEST_SECRET, "test-api-key"):
        assert secret not in sent


# ---- the waiting line ------------------------------------------------------------------------------------------------

def test_a_receipt_waits_until_it_has_settled(site, capsys):
    site.act("a")
    code, _, summary = run(site, capsys, after=SETTLE - 30)
    assert code == 0 and summary["built"] == 0 and site.custodian.posts == []


def test_an_outage_loses_nothing_and_stops_nothing(site, capsys):
    site.custodian.down = True
    site.act("a")
    code, alarms, summary = run(site, capsys)
    assert (code, alarms, summary["waiting"], summary["custodian_unavailable"]) == (0, [], 1, "ConnectionRefusedError")
    site.act("b")                                                                           # decisions go on
    run(site, capsys)
    site.custodian.down = False
    assert run(site, capsys)[2]["accepted"] == 2
    assert run(site, capsys)[2]["recorded"] == 2 and len(site.custodian.held) == 2


def test_a_record_that_waits_too_long_is_an_alarm(site, capsys):
    site.custodian.down = True
    site.act("a")
    run(site, capsys)
    code, alarms, _ = run(site, capsys, after=3600 + 2 * SETTLE)
    assert code == 2 and alarms == [{"alarm": "waiting_too_long", "records": 1}]


def test_a_lost_reply_resends_the_same_bytes_even_if_the_effect_log_has_moved_on(site, capsys):
    site.act("a")
    kept = site.custodian

    def loses_the_reply(method, path, body):
        kept(method, path, body)
        raise TimeoutError()

    site.custodian = loses_the_reply
    assert run(site, capsys)[2]["waiting"] == 1
    site.custodian = kept
    site.effect("late", "exec-a", "0" * 64)
    assert run(site, capsys)[0] == 0
    assert len(kept.posts) == 2 and kept.posts[0] == kept.posts[1] and len(kept.held) == 1


def test_a_job_the_custodian_forgot_is_sent_again(site, capsys):
    site.act("a")
    run(site, capsys)
    site.custodian.status.clear()
    run(site, capsys)
    assert len(site.custodian.posts) == 2 and run(site, capsys)[2]["recorded"] == 1


def test_stored_is_claimed_only_when_the_custodian_says_done(site, capsys):
    site.act("a")
    run(site, capsys)
    [case_id] = site.custodian.status
    for state in ("pending", "processing", "scheduled"):
        site.custodian.status[case_id] = state
        assert run(site, capsys)[2]["recorded"] == 0
    site.custodian.status[case_id] = "dead"
    code, alarms, summary = run(site, capsys)
    assert code == 2 and alarms[0]["alarm"] == "not_accepted" and summary["recorded"] == 0


@pytest.mark.parametrize("reply,code", [(401, 2), (409, 2), (422, 2), (302, 2), (429, 0), (503, 0)])
def test_a_refusal_is_an_alarm_and_a_busy_custodian_is_not(site, capsys, reply, code):
    site.act("a")
    site.custodian.reply = reply
    got, _, summary = run(site, capsys)
    assert got == code and summary["waiting"] == 1


# ---- a log that cannot be trusted ------------------------------------------------------------------------------------

def _resign(path, edit):
    """What the key holder can do: change a record and rebuild the whole log so that it verifies."""
    records = [json.loads(line)["record"] for line in path.read_text().splitlines()]
    edit(records)
    path.unlink()
    log = ReceiptLog(path, signer=SIGNER)
    for record in records:
        log.append(record)
    ReceiptLog(path, signer=SIGNER)                                                         # it verifies


@pytest.mark.parametrize("edit,says", [
    (lambda rs: rs[0].update(status="REJECTED"), "rewritten"),
    (lambda rs: rs.pop(), "no longer in the log"),
])
def test_a_log_rewritten_by_its_own_key_holder_is_caught(site, capsys, edit, says):
    site.act("a")
    site.act("b")
    run(site, capsys)
    if "no longer" in says:
        lines = site.receipts.read_text().splitlines(True)
        site.receipts.write_text("".join(lines[:-1]))
    else:
        _resign(site.receipts, edit)
    code, alarms, summary = run(site, capsys)
    assert code == 2 and alarms[0]["alarm"] == "refused" and says in alarms[0]["detail"]
    assert summary["built"] == 0


def test_what_was_built_before_a_rewrite_is_still_sent(site, capsys):
    site.custodian.down = True
    site.act("a")
    run(site, capsys)
    _resign(site.receipts, lambda rs: rs[0].update(status="REJECTED"))
    site.custodian.down = False
    assert run(site, capsys)[0] == 2
    assert cases(site)[0]["requested"]["effect"] == "applied"


@pytest.mark.parametrize("damage,alarm", [("edit", "log_unreadable"), ("key", "log_unreadable"), ("half-line", "log_unreadable"),
                                          ("no-receipts", "refused"), ("no-effects", "effect_log_missing"),
                                          ("bad-effect", "refused"), ("not-json", "refused"), ("no-zone", "refused"),
                                          ("repeated", "refused"), ("no-target", "refused"), ("a-list", "refused")])
def test_what_cannot_be_read_is_an_alarm_and_builds_nothing(site, capsys, monkeypatch, damage, alarm):
    result = site.act("a")
    slip = result["execution_context"].execution_id
    if damage == "edit":
        site.receipts.write_text(site.receipts.read_text().replace("APPROVED_AND_EXECUTED", "REJECTED"))
    elif damage == "key":
        monkeypatch.setenv("H_KEY", "another-key-of-enough-length-0123456789")
    elif damage == "half-line":
        with site.receipts.open("a") as fh:
            fh.write('{"receipt": ')
    elif damage == "no-receipts":
        site.receipts.unlink()
    elif damage == "no-effects":
        site.effects.unlink()
    else:
        now = datetime.now(timezone.utc).isoformat()
        site.effects.open("a").write({
            "bad-effect": json.dumps({"at": now}), "not-json": "{", "a-list": "[]",
            "no-zone": json.dumps({"effect_id": "z", "execution_id": None, "at": "2026-12-31T10:00:00"}),
            "repeated": json.dumps({"effect_id": "a-0", "execution_id": None, "at": now}),
            "no-target": json.dumps({"effect_id": "t", "execution_id": slip, "at": now})}[damage] + "\n")
    code, alarms, summary = run(site, capsys)
    assert code == 2 and [a["alarm"] for a in alarms] == [alarm] and summary["built"] == 0


# ---- keys, files and the wire ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("name,value", [("H_KEY", ""), ("H_DIGEST", ""), ("H_API", " "), ("H_DIGEST", "short"), ("H_DIGEST", SECRET)])
def test_a_missing_or_shared_key_is_a_misconfiguration(site, capsys, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert main(args(site), transport=site.custodian) == 3
    assert SECRET not in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--settle-after", "--clock-skew", "--max-wait"])
def test_a_time_that_is_not_a_time_is_a_misconfiguration(site, flag):
    assert main(args(site, **{flag: "nan"}), transport=site.custodian) == 3


def test_only_the_owner_can_read_the_outbox_and_a_symlink_is_refused(site, capsys):
    site.act("a")
    run(site, capsys)
    assert stat.S_IMODE(os.stat(site.outbox).st_mode) == 0o600
    link = site.tmp / "link.sqlite"
    link.symlink_to(site.tmp / "elsewhere.sqlite")
    assert main(args(site, **{"--outbox": link}), transport=site.custodian) == 3


@pytest.mark.parametrize("url", ["http://custodian.test", "ftp://custodian.test", "https://user:pw@custodian.test", "https://", "custodian.test"])
def test_the_api_key_is_never_sent_in_the_clear(url):
    with pytest.raises(HandoffRefused):
        http_transport(url, "k")


def test_a_redirect_is_not_followed():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/stolen")
            self.end_headers()
        do_GET = do_POST

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert http_transport(f"http://127.0.0.1:{server.server_port}", "k")("POST", "/submit-decision", "{}")[0] == 302
    finally:
        server.shutdown()
        server.server_close()
    assert seen == ["/submit-decision"]


def test_it_runs_as_its_own_process_and_survives_a_custodian_that_is_not_there(site, capsys):
    site.act("a")
    site.custodian.down = True
    run(site, capsys)                                                                       # built here, sent there
    done = subprocess.run([sys.executable, "-m", "custody_handoff", *args(site, **{"--url": "http://127.0.0.1:9"})],
                          cwd=os.path.dirname(os.path.abspath(__file__)), capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    summary = json.loads(done.stdout)["summary"]
    assert summary["waiting"] == 1 and summary["custodian_unavailable"]


def test_the_orchestrator_does_not_know_the_handoff_exists():
    here = os.path.dirname(os.path.abspath(__file__))
    users = [n for n in os.listdir(here) if n.endswith(".py") and "custody_handoff" in open(os.path.join(here, n)).read()]
    assert sorted(users) == ["custody_handoff.py", "test_custody_handoff.py"]


@pytest.mark.parametrize("how,fields", [({}, {"effect": "applied", "effect_count": 1}),
                                        ({"log": 0, "context": {"gateway_scope": "READ_ONLY"}}, {"effect": "none", "effect_count": 0})])
def test_the_contract_sentinel_os_checks(site, capsys, how, fields):
    """sentinel_os docs/action_custody_v1.md: its rule pack refuses any other shape, so a change here is a change there."""
    site.act("a", **how)
    run(site, capsys)
    [case] = cases(site)
    acted_on = {"acted_on"} if fields["effect"] == "applied" else set()
    assert case["requested"] == {**case["requested"], **fields, "report_agrees": True}
    assert set(case["requested"]) == {"effect", "effect_count", "report_agrees"} | acted_on
    assert set(case) == {"episode_id", "requested", "events", "outcome_reasons"}
    assert {e["domain"] for e in case["events"]} == {"governed_action"} and {e["episode_id"] for e in case["events"]} == {case["episode_id"]}
    receipt = json.loads(site.receipts.read_text().splitlines()[0])["receipt"]
    assert case["events"][0]["kind"] == "decision_recorded" and case["events"][0]["detail"]["receipt"] == {
        "sequence": 0, "receipt_hash": receipt["hash"], "previous": "", "record_hash": receipt["record_hash"], "written_at": receipt["written_at"]}


def test_a_refused_replay_is_not_charged_with_the_effect_of_the_approval_it_repeats(site, capsys):
    site.act("a")
    replay = site.act("a", log=0)
    assert replay["status"] == "REJECTED"
    lines = [json.loads(line) for line in site.receipts.read_text().splitlines()]
    lines[1]["record"]["execution_context"] = lines[0]["record"]["execution_context"]       # names the same slip
    effects = [json.loads(line) for line in site.effects.read_text().splitlines()]
    now = datetime.now(timezone.utc).timestamp() + SETTLE
    case = build_case(1, lines[1], effects, approved_ids(lines[:1]), now=now, settle_s=SETTLE, skew_s=5, digest_key=b"k" * 32)
    assert differs(case) == []
    run(site, capsys)
    assert [differs(c) for c in cases(site)] == [[], []]


def test_two_runs_at_once_keep_the_first_case_built(tmp_path):
    outbox = Outbox(tmp_path / "o.sqlite")
    for observed_at in (1, 2):
        outbox.add(0, {"episode_id": "c", "observed_at": observed_at}, "h", 0.0)
    assert json.loads(outbox.in_state("waiting", 9)[0][2])["observed_at"] == 1
