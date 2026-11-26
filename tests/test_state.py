import json
import os
import sqlite3
import subprocess
import sys
import threading

import pytest

from tests.conftest import bill
from tia import cli
from tia.session import session_dir
from tia.state import State, StateError

DUP_FLAG = {"code": "DUPLICATE", "severity": "block", "msg": "duplicate of S-001 (same IRN)"}


def seeded(session, n=3, **extra):
    st = State(session)
    bills = [bill(i) for i in range(1, n + 1)]
    for k, v in extra.items():
        bills[int(k[1:]) - 1].update(v)
    st.import_extraction(bills, {"pages": n})
    return st


def test_import_and_overview(locked):
    sid, *_ = locked
    with seeded(sid, 3, b3={"duplicate_of": "S-001", "flags": [DUP_FLAG]}) as st:
        ov = st.overview()
        assert ov["bills"] == 3 and ov["by_status"]["review"] == 2 and ov["by_status"]["skipped"] == 1
        assert ov["totals"]["total"] == "10048.00"  # skipped duplicate excluded
        assert ov["checks"]["extract"]["ok"] is True
        ev = st.events()
        assert ev[-1]["action"] == "extracted" and ev[-1]["actor"] == "system"
        assert all(e["profile_hash"] == st.profile_hash for e in ev)


def test_only_user_can_decide(locked):
    sid, *_ = locked
    with seeded(sid) as st:
        for actor in ("ai", "system"):
            with pytest.raises(StateError) as e:
                st.approve("S-001", 1, actor=actor)
            assert e.value.code == "USER_ONLY"
            for fn in (lambda: st.reject("S-001", 1, actor=actor, note="x"),
                       lambda: st.edit("S-001", 1, "total", "1.00", actor=actor),
                       lambda: st.override("S-001", 1, "X", actor=actor, note="n")):
                with pytest.raises(StateError, match="only the user"):
                    fn()
        r = st.approve("S-001", 1, actor="user", note="checked")
        assert r["status"] == "approved"
        b = st.bill("S-001")
        assert b["review"]["event_id"] == r["event_id"] and b["review"]["by"] == "user"
        ev = [e for e in st.events() if e["action"] == "approved"]
        assert ev[0]["actor"] == "user" and ev[0]["id"] == r["event_id"]


def test_stale_revision_is_refused(locked):
    sid, *_ = locked
    with seeded(sid) as st:
        st.suggest("S-001", "total", "5025.00", "words say five thousand twenty five")
        st.decide_suggestion(1, 1, accept=True, actor="user")  # rev 1 -> 2
        with pytest.raises(StateError) as e:
            st.approve("S-001", 1, actor="user")
        assert e.value.code == "STALE_BILL" and e.value.detail == {"rev": 2}
        assert st.approve("S-001", 2, actor="user")["status"] == "approved"


def test_suggestions_flow(locked):
    sid, *_ = locked
    with seeded(sid) as st:
        with pytest.raises(StateError, match="reason"):
            st.suggest("S-001", "total", "1.00", " ")
        with pytest.raises(StateError) as e:
            st.suggest("S-001", "seller.address", "x", "r")
        assert e.value.code == "NOT_EDITABLE"
        with pytest.raises(StateError):
            st.suggest("S-001", "total", "1.00", "r", actor="user")
        with pytest.raises(Exception):
            st.suggest("S-001", "total", 5025.0, "floats are refused")  # money.dec refuses floats
        s = st.suggest("S-001", "buyer.gstin", "08WKTPB2389Q1ZN", "printed …Q1Z5 is a one-character misread")
        with pytest.raises(StateError) as e:
            st.approve("S-001", 1, actor="user")
        assert e.value.code == "PENDING_SUGGESTIONS"
        st.decide_suggestion(s["suggestion"], 1, accept=False, actor="user")
        assert st.bill("S-001")["rev"] == 1  # rejecting does not change the bill
        s2 = st.suggest("S-001", "cgst", "383.23", "scan shows 383.23")
        r = st.decide_suggestion(s2["suggestion"], 1, accept=True, actor="user")
        b = st.bill("S-001")
        assert b["cgst"] == "383.23" and b["field_sources"]["cgst"].startswith("ai_suggestion_")
        assert r["rev"] == 2
        with pytest.raises(StateError):
            st.decide_suggestion(s2["suggestion"], 2, accept=True, actor="user")  # no longer pending


def test_blockers_need_override_with_note(locked):
    sid, *_ = locked
    with seeded(sid, 2, b2={"duplicate_of": "S-001", "flags": [DUP_FLAG]}) as st:
        with pytest.raises(StateError) as e:
            st.approve("S-002", 1, actor="user")
        assert e.value.code == "BAD_STATUS"  # skipped duplicates are not approvable
        with pytest.raises(StateError) as e:
            st.override("S-002", 1, "DUPLICATE", actor="user", note="  ")
        assert e.value.code == "NOTE_REQUIRED"
        r = st.override("S-002", 1, "DUPLICATE", actor="user", note="supplier re-issued; old one cancelled")
        assert r["status"] == "review" and r["rev"] == 2
        assert st.approve("S-002", 2, actor="user")["status"] == "approved"


def test_system_change_revokes_approval(locked):
    sid, *_ = locked
    with seeded(sid) as st:
        st.approve("S-001", 1, actor="user")
        b = st.bill("S-001")
        data = {k: v for k, v in b.items() if k not in ("status", "rev", "updated_at", "suggestions")}
        data["flags"] = [{"code": "ALREADY_IN_TALLY", "severity": "block", "msg": "x"}]
        st.update_from_system("S-001", data, "flagged_in_tally")
        assert st.bill("S-001")["status"] == "review"
        assert [e["action"] for e in st.events()][-2:] == ["flagged_in_tally", "approval_revoked"]


def test_edit_and_reopen(locked):
    sid, *_ = locked
    with seeded(sid) as st:
        r = st.edit("S-001", 1, "total", "₹5,025.00", actor="user", note="scan")
        assert r["new"] == "5025.00" and st.bill("S-001")["field_sources"]["total"] == "user"
        st.approve("S-001", 2, actor="user")
        with pytest.raises(StateError) as e:
            st.edit("S-001", 2, "total", "1.00", actor="user")
        assert e.value.code == "BAD_STATUS"
        st.reopen("S-001", actor="user")
        assert st.bill("S-001")["status"] == "review"
        st.reject("S-002", 1, actor="user", note="not ours")
        assert st.overview()["by_status"]["rejected"] == 1


def test_events_are_append_only(locked):
    sid, *_ = locked
    with seeded(sid) as st:
        with pytest.raises(sqlite3.IntegrityError):
            st.db.execute("UPDATE events SET actor='user'")
        with pytest.raises(sqlite3.IntegrityError):
            st.db.execute("DELETE FROM events")
        with pytest.raises(sqlite3.IntegrityError):
            st.db.execute("INSERT INTO events (ts, actor, action, profile_hash) VALUES ('x','robot','a','h')")


def test_reimport_refused_after_approval(locked):
    sid, *_ = locked
    with seeded(sid) as st:
        st.approve("S-001", 1, actor="user")
        with pytest.raises(StateError) as e:
            st.import_extraction([bill(1)], {})
        assert e.value.code == "HAS_DECISIONS"


def test_tampered_profile_refuses_state(locked):
    sid, *_ = locked
    seeded(sid).close()
    p = session_dir(sid) / "firm_profile.json"
    os.chmod(p, 0o666)
    raw = p.read_bytes()
    assert b"Demo Minerals" in raw
    p.write_bytes(raw.replace(b"Demo Minerals", b"Demo  Minerals"))  # one extra space, nothing else
    with pytest.raises(StateError.__mro__[1]) as e:  # SessionError
        State(sid)
    assert e.value.code == "FIRM_PROFILE_TAMPERED"


def test_concurrent_writers_threads(locked):
    """Dashboard (user) and agent (ai) writing at the same time: nothing lost, no 'database is locked'."""
    sid, *_ = locked
    seeded(sid, 5).close()
    errors = []

    def ai():
        with State(sid) as st:
            for i in range(40):
                try:
                    st.suggest(f"S-00{1 + i % 5}", "total", "5024.00", f"check {i}", replace=True)
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

    def user():
        with State(sid) as st:
            for i in range(40):
                try:
                    st.help_requested("S-001", {"topic": f"t{i}"})
                except Exception as e:  # noqa: BLE001
                    errors.append(e)
    ts = [threading.Thread(target=f) for f in (ai, user, ai, user)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors
    with State(sid) as st:
        acts = [e["action"] for e in st.events(limit=1000)]
        assert acts.count("suggested") == 80 and acts.count("help_requested") == 80
        # one pending suggestion per (bill, field): the rest were superseded, none lost
        assert len(st.suggestions(status="pending")) == 5
        assert len(st.suggestions(status="superseded")) == 75


def test_concurrent_writers_processes(locked):
    sid, _fake, home = locked
    seeded(sid, 2).close()
    code = ("import sys; from tia.state import State\n"
            "with State('S') as st:\n"
            "    for i in range(25): st.suggest('S-001','total','5024.00','p'+sys.argv[1]+str(i), replace=True)\n")
    env = dict(os.environ, TIA_HOME=str(home))
    procs = [subprocess.Popen([sys.executable, "-c", code, str(n)], env=env, cwd=os.getcwd()) for n in range(3)]
    with State(sid) as st:
        for i in range(25):
            st.help_requested("S-002", {"topic": i})
    assert all(p.wait(60) == 0 for p in procs)
    with State(sid) as st:
        assert len(st.suggestions(status="pending")) == 1
        assert len(st.suggestions(status="superseded")) == 74


def test_cli_summary_and_suggest(locked, capsys):
    sid, *_ = locked
    seeded(sid, 2, b2={"flags": [{"code": "BILL_ARITH_ERROR", "severity": "block", "msg": "18% of 4258 ≠ 766"}]}).close()
    assert cli.main(["state", "suggest", "--session", sid, "--bill", "S-001", "--field", "total",
                     "--value", "5025.00", "--reason", "words"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "prefilled" and out["new"] == "5025.00"
    assert cli.main(["state", "summary", "--session", sid, "--last", "5"]) == 0
    s = json.loads(capsys.readouterr().out)
    assert s["needs_review_count"] == 2 and s["pending_suggestions"] == 0
    assert s["blockers"][0]["code"] == "BILL_ARITH_ERROR"
    assert cli.main(["state", "bill", "--session", sid, "--bill", "S-002"]) == 0
    assert json.loads(capsys.readouterr().out)["blockers"][0]["code"] == "BILL_ARITH_ERROR"
    assert cli.main(["state", "events", "--session", sid, "--bill", "S-001"]) == 0
    ev = json.loads(capsys.readouterr().out)["events"]
    assert ev[0]["action"] == "prefilled" and ev[0]["actor"] == "ai"
    # there is deliberately no CLI way to approve
    assert cli.main(["state", "approve", "--session", sid, "--bill", "S-001"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "BAD_ARGUMENTS"


def test_prefill_is_confirmed_by_approve_never_overwrites_user_or_approved(locked):
    from tia.validate import corroborated
    sid, *_ = locked
    st = seeded(sid, 1)
    r = st.prefill("S-001", "seller.name", "Nova Electric Stores", "printed letterhead", source="agent_vision")
    assert r["status"] == "prefilled"
    b = st.bill("S-001")
    assert b["field_sources"]["seller.name"] == "ai" and b["ai_notes"]["seller.name"]["source"] == "agent_vision"
    ev = st.events(bill_id="S-001")[-2:]
    assert [e["actor"] for e in ev if e["action"] == "prefilled"] == ["ai"]
    with pytest.raises(StateError) as e:                    # the AI never approves
        st.approve("S-001", b["rev"], actor="ai")
    assert e.value.code == "BAD_ACTOR" or "user" in e.value.message
    # AI-filled items never confirm an AI-filled taxable (one reading, not two)
    st.prefill("S-001", "items", [{"desc": "x", "hsn": "8536", "qty": "1", "rate": "4258.00", "taxable": "4258.00",
                                   "gst_rate": "18"}], "printed line", source="agent_vision")
    st.prefill("S-001", "invoice_no", "GST/9", "printed", source="agent_vision")
    b = st.bill("S-001")
    assert {"taxable_total", "invoice_no"} <= set(corroborated(b)) and b["triage"] != "auto_ok"
    # the user's value wins
    st.edit("S-001", b["rev"], "invoice_no", "GST/1301", actor="user")
    with pytest.raises(StateError) as e:
        st.prefill("S-001", "invoice_no", "GST/9", "printed")
    assert e.value.code == "USER_VALUE"
    b = st.bill("S-001")
    st.approve("S-001", b["rev"], actor="user", tally={"mode": "accounting_invoice"})
    ap = [e for e in st.events(bill_id="S-001") if e["action"] == "approved"][-1]["payload"]["confirmed"]
    assert ap["ai_values"]["seller.name"] == "Nova Electric Stores" and "invoice_no" not in ap["ai_values"]
    assert ap["tally_side"] == {"mode": "accounting_invoice"}
    with pytest.raises(StateError) as e:                    # never changes an approved bill
        st.prefill("S-001", "seller.name", "Other", "x")
    assert e.value.code == "BAD_STATUS"
    st.close()
