"""Agent tools: `tia tally history` (read-only precedents), the per-company mapping, bulk approve."""
import json

import pytest

from tests.conftest import bill
from tests.test_posting import ITEM_BILL, SELLER, _approve, _calibrate, _load, _setup
from tia import history as H
from tia import mapping, posting
from tia.dashboard import server
from tia.session import state_dir
from tia.state import State, StateError
from tia.tally.export import TallyError, TallySession


@pytest.fixture
def item(locked):
    s, fake, home = locked
    _setup(fake, inventory=True)
    _calibrate(fake.port)
    return s, fake


def _post(s, *bills):
    _load(s, *bills)
    for b in bills:
        _approve(s, b["id"])
    r = posting.post(s, confirm=True)
    assert r["ok"] and r["verified"] == len(bills), r


def test_history_reports_precedents_and_excludes_test_vouchers(item):
    s, fake = item
    _post(s, bill(3, **ITEM_BILL), bill(4, **{**ITEM_BILL, "invoice_no": "E2E-0001"}))  # E2E-: never a precedent
    ts = TallySession(port=fake.port, timeout=5)
    h = H.history(ts, "Demo Minerals", SELLER)
    assert h["found"] == 1 and h["excluded_by_prefix"] == 1 and h["party_ledgers"] == ["Nova Electric Stores"]
    v = h["vouchers"][0]
    assert v["reference"] == "GST/1303" and v["mode"] == "Item Invoice"
    assert v["items"][0]["item"] == "Lime Stone Chips" and v["items"][0]["godown"] == "Main Location"
    assert v["items"][0]["purchase_ledger"] == "Purchase @5% Local"
    assert [x["ledger"] for x in v["ledgers"]["charge"]] == ["Freight Inward"]
    assert v["freight"].startswith("own ledger, in the GST base")
    assert set(v["ledgers"]) >= {"tax:CGST", "tax:SGST/UTGST", "round_off", "charge"}
    assert all(h["consistent"].values())
    (state_dir() / "learning.json").write_text(json.dumps({"exclude_prefixes": ["GST/"]}), encoding="utf-8")
    h2 = H.history(ts, "Demo Minerals", SELLER)
    assert h2["found"] == 1 and h2["vouchers"][0]["reference"] == "E2E-0001"


def test_history_period_trap_and_bad_gstin(item):
    s, fake = item
    _post(s, bill(3, **ITEM_BILL))
    ts = TallySession(port=fake.port, timeout=5)
    with pytest.raises(TallyError) as e:
        H.history(ts, "Demo Minerals", "08NWKFT4719H1Z7")
    assert e.value.code == "BAD_GSTIN"
    fake.period_trap = True                        # Tally serves its own period for every month asked
    with pytest.raises(TallyError) as e:
        H.history(ts, "Demo Minerals", SELLER)
    assert e.value.code == "TALLY_PERIOD" and "Alt+F2" in e.value.message


def test_mapping_learns_only_from_approved_bills_and_cites_them(item):
    s, fake = item
    _load(s, bill(3, **ITEM_BILL), bill(5, **{**ITEM_BILL, "invoice_no": "GST/1305"}))
    with pytest.raises(mapping.MappingError) as e:
        mapping.learn(s, "S-003")
    assert e.value.code == "NOT_APPROVED"
    _approve(s, "S-003", note="same as last month")
    r = mapping.learn(s, "S-003")
    f = r["entry"]["fields"]
    assert f["party_ledger"]["value"] == "Nova Electric Stores" and f["party_ledger"]["from"][0]["bill"] == "S-003"
    assert r["entry"]["charges"]["freight"]["fields"]["ledger"]["value"] == "Freight Inward"
    assert r["entry"]["items"][0]["fields"]["stock_item"]["value"] == "Lime Stone Chips"
    a = mapping.apply(s, SELLER)
    assert list(a["bills"]) == ["S-005"] and "GST/1303 (S-003" in a["citation"]
    # S-005's auto side already equals the mapping, so nothing new to suggest; a changed bill gets suggestions
    with State(s) as st:
        b = st.bill("S-005")
        st.edit("S-005", b["rev"], "tally.party_ledger", "Plain Expenses", actor="user")
    a = mapping.apply(s, SELLER)                                # the user's value is never overwritten
    assert a["bills"]["S-005"]["suggested"] == [] and "party_ledger" in a["bills"]["S-005"]["needs_decision"][0]
    with State(s) as st:
        b = st.bill("S-005")
        assert b["tally"]["party_ledger"] == "Plain Expenses" and b["status"] == "review"   # never approves
        st.edit("S-005", b["rev"], "tally.purchase_ledger", "Plain Expenses", actor="user")
    _load_more = mapping.apply(s, SELLER, bills=["S-005"])
    assert "purchase_ledger" not in _load_more["bills"]["S-005"]["suggested"]


def test_mapping_disagreement_is_left_to_the_user(item):
    s, fake = item
    _load(s, bill(3, **ITEM_BILL), bill(4, **{**ITEM_BILL, "invoice_no": "GST/1304"}),
          bill(5, **{**ITEM_BILL, "invoice_no": "GST/1305"}))
    _approve(s, "S-003")
    assert mapping.learn(s, "S-003")["entry"]["items"][0]["fields"]["purchase_ledger"]["value"] == "Purchase @5% Local"
    fake.ledgers["Purchase @5% Other"] = {"parent": "Purchase Accounts", "affects_stock": True}
    profile_items = [{"stock_item": "Lime Stone Chips", "godown": "Main Location", "purchase_ledger": "Purchase @5% Other"}]
    _approve(s, "S-004", items=profile_items)
    r = mapping.learn(s, "S-004")
    assert r["entry"]["items"][0]["fields"]["purchase_ledger"]["disputed"]
    vals, open_ = mapping.proposal(r["entry"], bill(5, **ITEM_BILL))
    assert "items" not in vals and any(x.startswith("items") for x in open_)


def test_mapping_refuses_overridden_bill(item):
    s, fake = item
    _load(s, bill(3, **ITEM_BILL, flags=[{"code": "X_TEST", "severity": "block", "msg": "test"}]))
    with State(s) as st:
        b = st.bill("S-003")
        st.override("S-003", b["rev"], "X_TEST", actor="user", note="checked against scan")
    _approve(s, "S-003")
    with pytest.raises(mapping.MappingError) as e:
        mapping.learn(s, "S-003")
    assert e.value.code == "OVERRIDDEN_BILL"


def test_bulk_approve_only_zero_flag_bills_after_one_reviewed(item):
    s, fake = item
    _load(s, bill(3, **ITEM_BILL), bill(4, **{**ITEM_BILL, "invoice_no": "GST/1304"}),
          bill(5, **{**ITEM_BILL, "invoice_no": "GST/1305"}),
          bill(6, **{**ITEM_BILL, "invoice_no": "GST/1306", "flags": [{"code": "W", "severity": "warn", "msg": "w"}]}))
    with State(s) as st:
        posting.refresh_lists(st)
        assert server.bulk_candidates(st, "S-003")["why_not"]            # nothing reviewed yet
    with State(s) as st:                                                # the user's own review of one bill
        b = st.bill("S-003")
        tv = server.tally_view(st, b)
        st.approve("S-003", b["rev"], actor="user", tally=tv["side"])
        c = server.bulk_candidates(st, "S-003")
        ids = [x["id"] for x in c["bills"]]
        assert c["why_not"] is None and "S-006" not in ids               # a flagged bill is never bulk-approved
        assert ids == [i for i in ("S-004", "S-005") if i in ids] and ids
        stale = [dict(x, side_digest="x") for x in c["bills"]]
        with pytest.raises(StateError) as e:
            server.bulk_approve(st, "S-003", stale)
        assert e.value.code == "BULK_CHANGED" and st.bill(ids[0])["status"] == "review"
        r = server.bulk_approve(st, "S-003", c["bills"])
        assert r["approved"] == ids
        ev = [e for e in st.events(bill_id=ids[0]) if e["action"] == "approved"][-1]
        assert ev["actor"] == "user" and ev["payload"]["via"] == "bulk"
        assert server.bulk_candidates(st, ids[0])["why_not"]             # a bulk-approved bill is no reference
        assert posting.approval_problem(st, st.bill(ids[0])) is None     # postable like any approval


def test_cli_history_and_mapping(item, capsys):
    from tia.cli import main
    s, fake = item
    _post(s, bill(3, **ITEM_BILL))
    assert main(["tally", "history", "--session", s, "--supplier", SELLER]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["found"] == 1 and out["vouchers"][0]["reference"] == "GST/1303"
    assert main(["mapping", "learn", "--session", s, "--bill", "S-003"]) == 0   # posted bills qualify
    capsys.readouterr()
    assert main(["mapping", "show", "--session", s]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["suppliers"][SELLER]["bills"] == 1
    assert main(["mapping", "apply", "--session", s]) != 0
    assert json.loads(capsys.readouterr().out)["code"] == "BAD_ARGUMENTS"
