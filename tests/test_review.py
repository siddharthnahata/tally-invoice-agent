import json
from datetime import date

import pytest

from tests.conftest import bill
from tia import cli
from tia import validate as V
from tia.review import needs, queue
from tia.state import State, StateError

TODAY = date(2026, 11, 24)
V_FIRM = {"gstin": "08WKTPB2389Q1ZN", "state_code": "08", "company_name": "Demo Minerals",
          "legal_name": "Demo Minerals", "fy_start": "2026-04-01", "books_from": "2026-04-01"}
HANDWRITTEN = {"code": "HANDWRITTEN", "severity": "warn", "msg": "low OCR confidence"}


def session(sid, bills, offline=False):
    st = State(sid)
    st.import_extraction(bills, {"pages": len(bills), "offline": offline})
    V.run_session(st, today=TODAY)
    return st


def test_queue_orders_blocked_first_and_names_the_fields(locked):
    sid, *_ = locked
    with session(sid, [bill(1, flags=[HANDWRITTEN]),                       # needs_review
                       bill(2, invoice_no=None, total=None),                # blocked
                       bill(3, duplicate_of="S-001",
                            flags=[{"code": "DUPLICATE", "severity": "block", "msg": "dup"}])]) as st:
        q = queue(st)
        assert q["vision_allowed"] is True
        assert [b["bill"] for b in q["bills"]] == ["S-002", "S-001"]  # skipped duplicate left out
        b2 = q["bills"][0]
        assert b2["triage"] == "blocked"
        assert {"invoice_no", "total"} <= {n["field"] for n in b2["need"]}
        assert b2["page_images"][0].endswith("p0002.png")
        assert b2["current"]["taxable_total"] == {"value": "4258.00", "source": None}


def test_needs_maps_flags_and_unconfirmed_fields():
    b = bill(1, flags=[{"code": "BUYER_GSTIN_INVALID", "severity": "block", "msg": "x"},
                       {"code": "QTY_RATE_UNCONFIRMED", "severity": "warn", "msg": "x"}],
             triage_reasons=["unconfirmed:invoice_date"])
    n = {x["field"]: x["why"] for x in needs(b)}
    assert n["buyer.gstin"] == ["BUYER_GSTIN_INVALID"] and "items" in n
    assert n["invoice_date"] == ["not confirmed by a second reading"]
    b["overrides"] = {"BUYER_GSTIN_INVALID": {"note": "ok"}}
    assert "buyer.gstin" not in {x["field"] for x in needs(b)}


def test_vision_suggestion_changes_nothing_until_the_user_accepts(locked):
    sid, *_ = locked
    with session(sid, [bill(1, total="5030.00")]) as st:
        before = st.bill("S-001")
        ev0 = len(st.events(limit=1000))
        r = st.suggest("S-001", "total", "5,024.00", "handwritten, read as 5024", actor="ai", source="agent_vision")
        after = st.bill("S-001")
        assert r["value"] == "5024.00" and r["source"] == "agent_vision"
        assert (after["rev"], after["status"], after["total"], after["triage"]) == \
            (before["rev"], before["status"], "5030.00", "blocked")
        acts = [e["action"] for e in st.events(limit=1000)[ev0:]]
        assert acts == ["suggested"]  # no revalidation, no status change
        with pytest.raises(StateError) as e:
            st.suggest("S-001", "total", "5024.00", "again", actor="ai", source="agent_vision")
        assert e.value.code == "SUGGESTION_EXISTS"
        with pytest.raises(StateError):
            st.approve("S-001", after["rev"], actor="ai")
        st.decide_suggestion(r["suggestion"], after["rev"], actor="user", accept=True)
        b = st.bill("S-001")
        assert b["total"] == "5024.00" and b["field_sources"]["total"] == f"agent_vision_{r['suggestion']}_accepted"
        assert "BILL_ARITH_ERROR" not in {f["code"] for f in b["flags"]}  # revalidated on accept
        assert V.sources(b)["total"] == "user"


def test_items_suggestion_for_a_handwritten_multiline_bill(locked):
    sid, *_ = locked
    lines = [{"desc": f"cable {i}", "hsn": "85444999", "qty": "2", "unit": "NOS", "rate": "100",
              "discount": "0", "taxable": "200.00", "gst_rate": "18"} for i in range(20)]
    with session(sid, [bill(1)]) as st:
        r = st.suggest("S-001", "items", json.dumps(lines), "20 handwritten lines", source="agent_vision")
        assert len(r["value"]) == 20 and r["value"][0]["qty"] == "2.000" and r["value"][0]["rate"] == "100.00"
        st.decide_suggestion(r["suggestion"], st.bill("S-001")["rev"], actor="user", accept=True)
        it = st.bill("S-001")["items"]
        assert len(it) == 20 and it[0]["sources"]["qty"].startswith("agent_vision_")
        with pytest.raises(StateError) as e:
            st.suggest("S-001", "items", json.dumps([{"price": 1}]), "x", source="agent_vision")
        assert e.value.code == "BAD_VALUE"


def test_offline_session_refuses_vision_reading(locked, capsys):
    sid, *_ = locked
    with session(sid, [bill(1, invoice_no=None)], offline=True) as st:
        q = queue(st)
        assert q["vision_allowed"] is False and "offline" in q["why_not"]
        with pytest.raises(StateError) as e:
            st.suggest("S-001", "invoice_no", "GST/1301", "read", source="agent_vision")
        assert e.value.code == "OFFLINE_SESSION"
        st.suggest("S-001", "invoice_no", "GST/1301", "from the words on page 2", source="ai")  # text-only still ok
    assert cli.main(["state", "suggest", "--session", sid, "--bill", "S-001", "--field", "total", "--value", "1.00",
                     "--reason", "x", "--source", "agent_vision"]) != 0
    assert "OFFLINE_SESSION" in capsys.readouterr().out


def test_cli_review_queue(locked, capsys):
    sid, *_ = locked
    session(sid, [bill(1, invoice_no=None)]).close()
    assert cli.main(["review", "queue", "--session", sid]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 1 and out["bills"][0]["need"][0]["field"] == "invoice_no"
    assert "agent_vision" in out["how"]


def test_normalise_values():
    assert State.normalise("invoice_date", "17-10-2026") == "2026-10-17"
    assert State.normalise("buyer.gstin", " 08wktpb2389q1zn ") == "08WKTPB2389Q1ZN"
    assert State.normalise("cgst", "1,234.5") == "1234.50"


def test_charges_and_items_sum_check(locked):
    sid, *_ = locked
    lines = [{"desc": "sheet", "qty": "5", "rate": "1695", "taxable": "8475.00", "gst_rate": "18"}]
    b = bill(1, taxable_total="8725.00", items=lines, charges=[], cgst="785.25", sgst="785.25",
             round_off="0.50", total="10296.00")
    r = V.validate_bill(b, V_FIRM, TODAY)["bill"]
    assert "ITEMS_SUM_MISMATCH" in {f["code"] for f in r["flags"]}
    r = V.validate_bill(dict(b, charges=[{"desc": "Cartage", "amount": "250.00"}]), V_FIRM, TODAY)["bill"]
    assert "ITEMS_SUM_MISMATCH" not in {f["code"] for f in r["flags"]}
    assert State.normalise("charges", '[{"desc": "Cartage", "amount": "250"}]') == [{"desc": "Cartage",
                                                                                    "amount": "250.00"}]
    with pytest.raises(StateError):
        State.normalise("charges", '[{"desc": "Cartage"}]')


def test_user_value_resolves_the_extraction_flags_about_that_field(locked):
    sid, *_ = locked
    stale = [{"code": "WORDS_MISMATCH", "severity": "warn", "msg": "words 27972 vs 1332"},
             {"code": "INVOICE_NO_AMBIGUOUS", "severity": "warn", "msg": "2424 or 2421"}]
    with session(sid, [bill(1, total="5024.00", flags=stale)]) as st:
        b = st.bill("S-001")
        r = st.edit("S-001", b["rev"], "invoice_no", "GST/1301", actor="user", note="from scan")
        codes = {f["code"] for f in st.bill("S-001")["flags"]}
        assert "INVOICE_NO_AMBIGUOUS" not in codes and "WORDS_MISMATCH" in codes
        ev = [e for e in st.events() if e["action"] == "edited"][-1]
        assert ev["payload"]["resolved_flags"] == ["INVOICE_NO_AMBIGUOUS"]
        st.edit("S-001", r["rev"], "total", "5024.00", actor="user")
        assert "WORDS_MISMATCH" not in {f["code"] for f in st.bill("S-001")["flags"]}


def test_unique_gstin_repair_is_offered_as_a_system_suggestion(locked):
    sid, *_ = locked
    with session(sid, [bill(1, seller={"gstin": "08MWOPT3614K1ZX", "name": "Tarun"})]) as st:
        s = [x for x in st.suggestions(status="pending") if x["field"] == "seller.gstin"]
        assert [(x["value"], x["source"]) for x in s] == [("08MWDPT3614K1ZX", "system")]
        assert st.bill("S-001")["seller"]["gstin"] == "08MWOPT3614K1ZX"  # never applied by itself


def test_cli_gstin_check(capsys):
    assert cli.main(["gstin", "check", "08MWOPT3614K1ZX", "08WKTPB2389Q1ZN"]) == 0
    r = json.loads(capsys.readouterr().out)["results"]
    assert r[0]["valid"] is False and r[0]["unique_repair"] == "08MWDPT3614K1ZX"
    assert r[1]["valid"] is True and r[1]["pan_holder"] == "Individual" and r[1]["state"] == "Rajasthan"


def test_after_accepting_an_invalid_gstin_the_firm_gstin_is_offered_once(locked):
    sid, *_ = locked
    with session(sid, [bill(1, buyer={"gstin": None, "name": "Demo Minerals"})]) as st:
        s = st.suggest("S-001", "buyer.gstin", "08WKTPB2389Q1Z5", "handwritten, as written", source="agent_vision")
        st.decide_suggestion(s["suggestion"], st.bill("S-001")["rev"], accept=True, actor="user")
        pend = st.suggestions("S-001", "pending")
        assert [(p["field"], p["value"], p["source"]) for p in pend] == [("buyer.gstin", "08WKTPB2389Q1ZN", "system")]
        st.decide_suggestion(pend[0]["id"], st.bill("S-001")["rev"], accept=False, actor="user")
        b = st.bill("S-001")
        st.edit("S-001", b["rev"], "buyer.name", "Demo Minerals", actor="user")  # another change: no re-offer
        assert not st.suggestions("S-001", "pending")
