"""Approved bills -> vouchers -> fake Tally: plan, post, every gate, read-back (tia/posting.py)."""
import json
from decimal import Decimal

import pytest

from tests.conftest import bill
from tia import posting, setup
from tia.session import require_locked, state_dir, value
from tia import trials as TR
from tia.state import State, StateError
from tia.tally import masters as M
from tia.tally.export import TallySession

SELLER = "08NWKFT4719H1Z9"
GST_OK = {"passed": True}


def _calibrate(port, *, item_charges=True, acc_charges=False, backup=True, session="S", trials=True):
    """Live posting allowed: a fresh backup of the session's company and passed trial posts on its copy (all modes),
    plus an (optional, advanced) calibration record of another test company."""
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "tally_calibration.json").write_text(json.dumps({
        "passed": True, "tally_host": "127.0.0.1", "tally_port": port, "test_company": "Calib Test Co",
        "test_company_guid": "00000000-0000-4000-8000-0000000000aa", "modes": {
            "accounting_invoice": {"passed": True, "gst_status": GST_OK, "charges": {"passed": acc_charges}},
            "item_invoice": {"passed": True, "gst_status": GST_OK, "charges": {"passed": item_charges}}}}),
        encoding="utf-8")
    if backup:
        fresh_backup(session)
    if trials:
        passed_trials(session)


def passed_trials(session="S", modes=TR.MODE_KEYS):
    profile, _ = require_locked(session)
    for m in modes:
        TR.record_trial(value(profile, "company_guid"), m, {"status": "passed", "bill": f"T-{m}", "total": "1.00",
                                                             "reference": "T", "at": "2026-11-27T10:00:00"})


def fresh_backup(session="S"):
    """The user took a Tally backup today and it was recorded (`tia setup backup`)."""
    profile, _ = require_locked(session)
    folder = state_dir().parent / "backups"
    folder.mkdir(exist_ok=True)
    (folder / "TBK10000.001").write_bytes(b"backup")
    return setup.record_backup(value(profile, "company_name"), value(profile, "company_guid"), str(folder))


def _setup(fake, *, inventory=False):
    fake.ledgers.update({
        "Nova Electric Stores": {"parent": "Sundry Creditors", "gstin": SELLER, "reg_type": "Regular",
                                 "pos": "Rajasthan", "state": "Rajasthan"},
        "Input CGST": {"parent": "Duties & Taxes", "duty_head": "CGST", "tax_type": "GST"},
        "Input SGST": {"parent": "Duties & Taxes", "duty_head": "SGST/UTGST", "tax_type": "GST"},
        "Round Off": {"parent": "Indirect Expenses"},
        "Plain Expenses": {"parent": "Indirect Expenses"},
    })
    ts = TallySession(port=fake.port, timeout=5)
    gd = M.GstDetails("Goods", "85444999", Decimal("18"), "20260401")
    r = ts.import_xml("m", M.import_envelope("Demo Minerals", "All Masters",
                                             M.gst_ledger("Electrical Goods @18%", "Purchase Accounts", gd,
                                                          affects_stock=False)))
    assert r["ok"]
    if inventory:
        fake.companies[0]["features"] = {"ISINVENTORYON": "Yes"}
        fake.stock_items["Lime Stone Chips"] = {"unit": "MT", "hsn": "25210090"}
        fake.ledgers["Purchase @5% Local"] = {"parent": "Purchase Accounts", "affects_stock": True}
        fake.ledgers["Freight Inward"] = {"parent": "Direct Expenses", "appropriate_for": "GST",
                                          "appropriate_to": "Goods", "method": "Based on Value"}


ITEM_BILL = dict(
    items=[{"desc": "Lime Stone Chips", "hsn": "25210090", "qty": "30.000", "unit": "MT", "rate": "815.00",
            "discount": "2", "taxable": "23961.00", "gst_rate": "5"}],
    charges=[{"desc": "Freight", "amount": "500.00", "gst_rate": "5"}],
    taxable_total="24461.00", cgst="611.53", sgst="611.53", round_off="-0.06", total="25684.00")


def _approve(session, bid, note="checked", side=None, **changes):
    profile, _ = require_locked(session)
    with State(session) as st:
        L = posting.stored_lists(st) or posting.refresh_lists(st)
        b = st.bill(bid)
        r = posting.resolve(b, L, posting.firm_of(profile))
        s = side or r["side"]
        s.update(changes)
        return st.approve(bid, b["rev"], actor="user", note=note, tally=s), r


def _load(session, *bills):
    with State(session) as st:
        st.import_extraction(list(bills), {})


@pytest.fixture
def acc(locked):
    s, fake, home = locked
    _setup(fake)
    _calibrate(fake.port)
    _load(s, bill(1))
    return s, fake


def test_accounting_invoice_end_to_end(acc):
    s, fake = acc
    _, r = _approve(s, "S-001")
    assert r["side"]["party_ledger"] == "Nova Electric Stores"
    assert r["side"]["purchase_ledger"] == "Electrical Goods @18%"
    assert r["side"]["mode"] == "accounting_invoice" and not [w for w in r["warnings"] if w["severity"] == "block"]
    p = posting.plan(s)
    v = p["vouchers"][0]
    assert v["ready"] and p["ready"] == 1 and p["writes"] == "none (dry run)" and p["masters_to_create"] == []
    assert v["lines"][-1] == {"ledger": "TOTAL (Σ = 0)", "dr": "5024.44", "cr": "5024.44"}
    assert not fake.imports[1:]                         # plan sent nothing (only the master in _setup)
    res = posting.post(s, confirm=True)
    assert res["ok"] and res["posted"] == 1 and res["verified"] == 1, res
    vch = fake.vouchers[-1]
    assert vch["reference"] == "GST/1301" and vch["narration"].startswith("Imported by tally-invoice-agent · PDF p.1 · firm ")
    assert vch["narration"].endswith("· note: checked")
    assert {l["ledger"]: l["amount"] for l in vch["lines"]} == {
        "Nova Electric Stores": "5024.00", "Electrical Goods @18%": "-4258.00", "Input CGST": "-383.22",
        "Input SGST": "-383.22", "Round Off": "0.44"}
    with State(s) as st:
        b = st.bill("S-001")
    assert b["status"] == "posted" and b["post"]["readback"]["ok"]
    assert "GSTOVRDNSTOREDNATURE" in fake.imports[-1]   # the calibrated accounting line fields
    again = posting.post(s, confirm=True)               # posted bills are never sent twice
    assert again["posted"] == 0 and len(fake.vouchers) == 1


def test_post_needs_confirm(acc):
    s, _ = acc
    _approve(s, "S-001")
    with pytest.raises(posting.PostError) as e:
        posting.post(s, confirm=False)
    assert e.value.code == "CONFIRM_REQUIRED"


def test_unapproved_and_side_less_approvals_are_refused(acc):
    s, fake = acc
    assert posting.plan(s)["vouchers"] == []            # nothing approved
    with State(s) as st:
        st.approve("S-001", 1, actor="user")            # no Tally side frozen
    p = posting.plan(s)
    assert p["vouchers"][0]["code"] == "NO_TALLY_SIDE_APPROVED"
    assert posting.post(s, confirm=True)["results"]["S-001"]["code"] == "NO_TALLY_SIDE_APPROVED"
    assert len(fake.vouchers) == 0


def test_bill_changed_after_approval_is_refused(acc):
    s, fake = acc
    _approve(s, "S-001")
    with State(s) as st:                                # a change that bypassed state.py
        row = st.db.execute("SELECT data FROM bills WHERE id='S-001'").fetchone()
        d = json.loads(row["data"])
        d["total"] = "5025.00"
        st.db.execute("UPDATE bills SET data=? WHERE id='S-001'", (json.dumps(d),))
    assert posting.post(s, confirm=True)["results"]["S-001"]["code"] == "EDITED_AFTER_APPROVAL"
    assert len(fake.vouchers) == 0


def test_reopen_and_edit_needs_new_approval(acc):
    s, fake = acc
    _approve(s, "S-001")
    with State(s) as st:
        r = st.reopen("S-001", actor="user")
        st.edit("S-001", r["rev"], "tally.round_off_ledger", "Round Off", actor="user")
    assert posting.plan(s)["vouchers"] == []            # back in review: not selected


def test_already_in_tally_is_not_posted(acc):
    s, fake = acc
    _approve(s, "S-001")
    fake.vouchers.append({"date": "20261012", "type": "Purchase", "number": 9, "reference": "GST/1301",
                          "party": "Nova Electric Stores", "party_gstin": SELLER, "narration": "by hand",
                          "lines": [{"ledger": "Nova Electric Stores", "dp": "No", "amount": "5024.00"},
                                    {"ledger": "Plain Expenses", "dp": "Yes", "amount": "-5024.00"}]})
    res = posting.post(s, confirm=True)
    assert res["results"]["S-001"]["code"] == "ALREADY_IN_TALLY" and len(fake.vouchers) == 1


def test_uncertain_gst_status_is_a_failed_post(acc):
    s, fake = acc
    _approve(s, "S-001")
    fake.gst_uncertain.add("GST/1301")
    res = posting.post(s, confirm=True)
    rb = res["results"]["S-001"]["readback"]
    assert not res["ok"] and res["posted"] == 1 and not rb["ok"]
    assert any("GST_STATUS_UNCERTAIN" in p for p in rb["problems"])


def test_no_gst_ledger_refused_and_masters_listed(acc):
    s, fake = acc
    _approve(s, "S-001", purchase_ledger="Plain Expenses")
    p = posting.plan(s)
    assert p["vouchers"][0]["code"] == "LEDGER_GST_NOT_APPLICABLE"
    with State(s) as st:
        r = st.reopen("S-001", actor="user")
    _approve(s, "S-001", party_ledger="Nova Electric (new)", purchase_ledger="Electrical Goods @18%")
    p = posting.plan(s)
    m = p["masters_to_create"]
    assert [x["name"] for x in m] == ["Nova Electric (new)"] and m[0]["kind"] == "party"
    assert ("GSTIN", SELLER) in [tuple(x) for x in m[0]["show"]]
    assert posting.create_masters(s, confirm=False)["writes"].startswith("none")
    assert "Nova Electric (new)" not in fake.ledgers
    assert posting.create_masters(s, confirm=True)["ok"]
    assert fake.ledgers["Nova Electric (new)"]["gstin"] == SELLER


def test_accounting_charges_refused(acc):
    s, fake = acc
    _load(s, bill(2, charges=[{"desc": "Freight", "amount": "100.00", "gst_rate": "18"}],
                  items=[{"desc": "cable", "hsn": "85444999", "taxable": "4158.00", "gst_rate": "18"}]))
    _approve(s, "S-002", charge_ledgers=["Plain Expenses"])
    assert posting.plan(s)["vouchers"][0]["code"] in ("CHARGE_NOT_IN_GST_BASE", "CHARGES_NOT_CALIBRATED")


def test_firm_changed_in_tally_stops_post(acc):
    s, fake = acc
    _approve(s, "S-001")
    fake.companies[0]["name"] = "Demo Minerals (renamed)"
    from tia.session import SessionError
    with pytest.raises(SessionError) as e:
        posting.post(s, confirm=True)
    assert e.value.code == "FIRM_CHANGED_IN_TALLY" and len(fake.vouchers) == 0


def test_item_invoice_with_freight(locked):
    s, fake, _ = locked
    _setup(fake, inventory=True)
    _calibrate(fake.port)
    _load(s, bill(3, **ITEM_BILL))
    _, r = _approve(s, "S-003")
    side = r["side"]
    assert side["mode"] == "item_invoice" and side["charge_ledgers"] == ["Freight Inward"]
    assert side["items"] == [{"stock_item": "Lime Stone Chips", "godown": "Main Location",
                              "purchase_ledger": "Purchase @5% Local"}]
    res = posting.post(s, confirm=True)
    assert res["ok"] and res["verified"] == 1, res
    assert res["stock"]["Lime Stone Chips"] == {"before": "0", "after": "30.000", "expected": "30.000", "ok": True}
    xml = fake.imports[-1]
    assert "<APPROPRIATEFOR>GST</APPROPRIATEFOR>" in xml and "<DISCOUNT>2</DISCOUNT>" in xml


def test_item_charges_are_built_in_and_units_must_match(locked):
    s, fake, _ = locked
    _setup(fake, inventory=True)
    _calibrate(fake.port, item_charges=False)          # an old local calibration record no longer decides
    bad = dict(ITEM_BILL, items=[dict(ITEM_BILL["items"][0], unit="Bags")])
    _load(s, bill(3, **ITEM_BILL), bill(4, **bad))
    _approve(s, "S-003")
    v = posting.plan(s)["vouchers"][0]
    assert v["ready"] and v["trial_mode"] == "item_invoice_charges", v
    with State(s) as st:
        L = posting.stored_lists(st)
        r = posting.resolve(st.bill("S-004"), L, posting.firm_of(require_locked(s)[0]))
    assert "UNIT_MISMATCH" in [w["code"] for w in r["warnings"]]


def test_tally_fields_validated(acc):
    s, _ = acc
    with State(s) as st:
        with pytest.raises(StateError):
            st.edit("S-001", 1, "tally.mode", "ledger_only", actor="user")
        with pytest.raises(StateError):
            st.edit("S-001", 1, "tally.tax_ledgers", {"VAT": "x"}, actor="user")
        r = st.edit("S-001", 1, "tally.items", '[{"stock_item": "A", "godown": "Main"}]', actor="user")
        assert r["new"] == [{"godown": "Main", "purchase_ledger": None, "stock_item": "A"}]
        with pytest.raises(StateError):
            st.edit("S-001", r["rev"], "tally.party_ledger", "X", actor="ai")


def test_multi_hsn_bill_into_ledger_without_hsn(acc):
    s, fake = acc
    ts = TallySession(port=fake.port, timeout=5)
    gd = M.GstDetails("Goods", "", Decimal("18"), "20260401")
    assert ("HSN/SAC", "(blank)") in M.describe_gst_ledger("Purchase @18% Goods", "Purchase Accounts", gd,
                                                           affects_stock=False)
    assert ts.import_xml("m", M.import_envelope("Demo Minerals", "All Masters", M.gst_ledger(
        "Purchase @18% Goods", "Purchase Accounts", gd, affects_stock=False)))["ok"]
    _load(s, bill(2, items=[{"desc": "contactor", "hsn": "85369090", "taxable": "3000.00", "gst_rate": "18"},
                            {"desc": "wire", "hsn": "854460", "taxable": "1258.00", "gst_rate": "18"}]))
    with State(s) as st:
        posting.refresh_lists(st)
    _approve(s, "S-002", purchase_ledger="Purchase @18% Goods")
    profile, _ = require_locked(s)
    with State(s) as st:
        b = st.bill("S-002")
        w = posting.side_warnings(b, b["review"]["tally"], posting.stored_lists(st), posting.firm_of(profile))
    assert [x["severity"] for x in w if x["code"] == "LEDGER_HSN_BLANK"] == ["warn"]
    c = json.loads((state_dir() / "tally_calibration.json").read_text("utf-8"))
    c["modes"]["accounting_invoice"]["ledger_without_hsn"] = {"passed": False, "evidence": "CAL-ACC/008"}
    (state_dir() / "tally_calibration.json").write_text(json.dumps(c), encoding="utf-8")
    p = posting.plan(s)
    assert p["vouchers"][0]["code"] == "LEDGER_HSN_NOT_CALIBRATED"        # the advanced check FAILED here
    c["modes"]["accounting_invoice"].pop("ledger_without_hsn")
    (state_dir() / "tally_calibration.json").write_text(json.dumps(c), encoding="utf-8")
    p = posting.plan(s)                                                    # built in: allowed
    assert p["vouchers"][0]["ready"] and p["vouchers"][0]["trial_mode"] == "accounting_blank_hsn"
    res = posting.post(s, confirm=True)
    assert res["ok"] and res["verified"] == 1, res
    xml = fake.imports[-1]
    assert "<GSTHSNNAME></GSTHSNNAME>" in xml and "Purchase @18% Goods" in xml


def test_goods_with_qty_as_accounting_invoice_into_non_stock_ledger(locked):
    s, fake, _ = locked
    _setup(fake, inventory=True)
    _calibrate(fake.port)
    goods = [{"desc": "cable", "hsn": "85444999", "qty": "10", "unit": "MTR", "rate": "425.80",
              "taxable": "4258.00", "gst_rate": "18"}]
    _load(s, bill(4, items=goods), bill(5, items=goods))
    _approve(s, "S-004", mode="accounting_invoice", purchase_ledger="Electrical Goods @18%", items=[])
    profile, _ = require_locked(s)
    with State(s) as st:
        b = st.bill("S-004")
        w = posting.side_warnings(b, b["review"]["tally"], posting.stored_lists(st), posting.firm_of(profile))
    assert [x["severity"] for x in w if x["code"] == "GOODS_NOT_IN_STOCK"] == ["block"]   # first time: ✗
    res = posting.post(s, confirm=True, only=["S-004"])       # even if approved around the dashboard: refused
    assert res["results"]["S-004"]["code"] == "GOODS_NOT_IN_STOCK" and not fake.vouchers
    with State(s) as st:
        with pytest.raises(StateError) as e:                  # the AI can never answer for the user
            st.set_not_stock("S-004", confirm=True, actor="ai")
        assert e.value.code == "USER_ONLY"
        r = st.set_not_stock("S-004", confirm=True, actor="user")
        assert r["stock_treatment"]["value"] == "not_stock"
        assert st.events(bill_id="S-004")[-1]["action"] == "supplier_not_stock_confirmed"
    from tia import mapping
    saved = mapping.load(value(profile, "company_guid"))["suppliers"][SELLER]["stock_treatment"]
    assert saved["bill"] == "S-004" and saved["confirmed_by"] == "user"
    with State(s) as st:
        b = st.bill("S-004")
        w = posting.side_warnings(b, b["review"]["tally"], posting.stored_lists(st), posting.firm_of(profile))
    assert [x["severity"] for x in w if x["code"] == "GOODS_NOT_IN_STOCK"] == ["info"]
    res = posting.post(s, confirm=True, only=["S-004"])
    assert res["ok"] and res["verified"] == 1, res
    # a later bill from the same supplier reuses the answer: no question again
    _approve(s, "S-005", mode="accounting_invoice", purchase_ledger="Electrical Goods @18%", items=[])
    with State(s) as st:
        b = st.bill("S-005")
        w = posting.side_warnings(b, b["review"]["tally"], posting.stored_lists(st), posting.firm_of(profile))
    assert [x["severity"] for x in w if x["code"] == "GOODS_NOT_IN_STOCK"] == ["info"]
    # mapping learn keeps the answer
    mapping.learn(s, "S-004")
    assert mapping.stock_treatment(value(profile, "company_guid"), SELLER)["value"] == "not_stock"


def test_accounting_readback_ignores_empty_inventory_tag_and_reverify_is_read_only(acc):
    # live TallyPrime exports an empty <ALLINVENTORYENTRIES.LIST> on an accounting invoice (E2E vouchers 13/14);
    # the fake does the same, so this post would fail its read-back if that tag counted as a stock line
    s, fake = acc
    _load(s, bill(2))
    _approve(s, "S-002")
    res = posting.post(s, confirm=True)
    assert res["ok"] and res["verified"] == 1, res
    assert "<ALLINVENTORYENTRIES.LIST> </ALLINVENTORYENTRIES.LIST>" in fake.voucher_xml(fake.vouchers[-1])
    n_imports = len(fake.imports)
    r = posting.reverify(s, ["S-002"])
    assert r["ok"] and r["results"]["S-002"]["readback"]["rechecked_at"] and len(fake.imports) == n_imports
    with pytest.raises(posting.PostError):
        posting.reverify(s, [])
