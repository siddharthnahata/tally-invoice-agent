from datetime import date

import pytest

from tests.conftest import bill
from tia import gstin as G
from tia import validate as V
from tia.state import State

FIRM = {"gstin": "08WKTPB2389Q1ZN", "state_code": "08", "state": "Rajasthan", "company_name": "Demo Minerals",
        "legal_name": "Demo Minerals", "fy_start": "2026-04-01", "books_from": "2026-04-01",
        "current_period_from": "2026-04-01", "current_period_to": "2027-03-31"}
TODAY = date(2026, 11, 24)
PRINTED_ALL = {k: "ocr" for k in ("invoice_no", "invoice_date", "taxable_total", "cgst", "sgst", "total",
                                  "seller.gstin", "buyer.gstin")}


def codes(b, **kw):
    r = V.validate_bill(bill(1, **kw) if not isinstance(b, dict) else b, FIRM, TODAY)
    return {f["code"] for f in r["bill"]["flags"]}, r


def confirmed(**kw):
    """A bill every key field of which has a second, independent reading."""
    b = bill(1, field_sources=dict(PRINTED_ALL), field_conf={"invoice_no": 0.99, "invoice_date": 0.99},
             items=[{"qty": "5.225", "rate": "815.00", "taxable": "4258.38", "gst_rate": "18"}],
             taxable_total="4258.38", cgst="383.25", sgst="383.25", round_off="0.12", total="5025.00",
             total_in_words_value="5025.00", tax_in_words_value="766.50")
    b.update(kw)
    return b


# ---------------------------------------------------------------- arithmetic (rule 3)

def test_clean_bill_has_no_validation_flags():
    c, r = codes(confirmed())
    assert not {x for x in c if x not in ("BUYER_NAME_MISMATCH",)}, c
    assert r["bill"]["triage"] == "auto_ok"


def test_round_off_within_one_rupee_is_warn_and_keeps_printed_figures():
    # Shri Kaveri #279: 4258 + 383 + 383 = 5024, bill says 5023; and 9% of 4258 is 383.22
    b = bill(1, taxable_total="4258.00", cgst="383.00", sgst="383.00", round_off="-1.00", total="5023.00",
             items=[{"taxable": "4258.00", "gst_rate": "18"}])
    c, r = codes(b)
    f = next(f for f in r["bill"]["flags"] if f["code"] == "BILL_ARITH_ERROR")
    assert f["severity"] == "warn" and "-1.00" in f["msg"]
    assert r["bill"]["total"] == "5023.00" and r["bill"]["cgst"] == "383.00"  # never recomputed


def test_difference_over_one_rupee_blocks():
    c, r = codes(bill(1, total="5030.00"))
    f = next(f for f in r["bill"]["flags"] if f["code"] == "BILL_ARITH_ERROR")
    assert f["severity"] == "block" and r["bill"]["triage"] == "blocked"


def test_tax_rate_and_qty_rate_and_words_checks():
    c, _ = codes(bill(1, cgst="390.00", sgst="383.22", total="5031.00", round_off="-0.44"))
    assert {"BILL_ARITH_ERROR", "CGST_SGST_DIFFER"} <= c
    c, _ = codes(bill(1, items=[{"qty": "10.000", "rate": "500.00", "taxable": "4258.00", "gst_rate": "18"}]))
    assert "QTY_RATE_MISMATCH" in c
    c, _ = codes(bill(1, total_in_words_value="5420.00"))
    assert "WORDS_MISMATCH" in c
    c, _ = codes(bill(1, round_off="-0.10", field_sources={"round_off": "ocr"}))
    assert "ROUND_OFF_MISMATCH" in c


def test_igst_rate_check():
    c, _ = codes(bill(1, seller={"gstin": "27AAPFU0939F1ZV", "name": "X"}, cgst="0.00", sgst="0.00",
                      igst="700.00", total="4958.00", round_off="0.00"))
    assert "BILL_ARITH_ERROR" in c


# ---------------------------------------------------------------- required / provenance

def test_missing_and_inferred_fields_block():
    c, r = codes(bill(1, invoice_no=None, invoice_date=None, field_sources={"total": "inferred"}))
    assert {"MISSING_INVOICE_NO", "MISSING_INVOICE_DATE", "AMOUNT_UNCONFIRMED"} <= c
    assert r["bill"]["triage"] == "blocked"
    c, _ = codes(bill(1, cgst="0.00", sgst="0.00", total="5024.00"))
    assert "TAX_NOT_READ" in c or "BILL_ARITH_ERROR" in c
    c, _ = codes(bill(1, seller={"gstin": None, "name": "X"}))
    assert "MISSING_SELLER_GSTIN" in c
    c, _ = codes(bill(1, seller={"gstin": "08NWKFT4719H1Z7", "name": "X"}))
    assert "SELLER_GSTIN_INVALID" in c


# ---------------------------------------------------------------- Firm Check

def rows(b):
    r = V.validate_bill(b, FIRM, TODAY)
    return {x["check"]: x for x in r["bill"]["firm_check"]}, r


def test_buyer_gstin_checksum_failure_suggests_firm_gstin_but_does_not_apply_it():
    # Orbit #675: buyer printed 08WKTPB2389Q1Z5 (wrong check character)
    fc, r = rows(bill(1, buyer={"gstin": "08WKTPB2389Q1Z5", "name": "Demo Minerals"}))
    assert fc["Buyer GSTIN"]["result"] == "fail"
    assert any(f["code"] == "BUYER_GSTIN_INVALID" and f["severity"] == "block" for f in r["bill"]["flags"])
    assert r["bill"]["buyer"]["gstin"] == "08WKTPB2389Q1Z5"  # unchanged
    assert [(f, v) for f, v, _ in r["suggestions"]] == [("buyer.gstin", "08WKTPB2389Q1ZN")]


def test_buyer_other_registration_and_other_firm():
    other_state = G.check_char("27WKTPB2389Q1Z")
    fc, _ = rows(bill(1, buyer={"gstin": "27WKTPB2389Q1Z" + other_state, "name": "Demo Minerals"}))
    assert fc["Buyer GSTIN"]["result"] == "fail" and "other registration" in fc["Buyer GSTIN"]["detail"] \
        or "another registration" in fc["Buyer GSTIN"]["detail"]
    assert fc["Buyer state"]["result"] == "fail"
    fc, r = rows(bill(1, buyer={"gstin": "08CRLCA7343Q1ZX", "name": "Nova"}))
    assert any(f["code"] == "BUYER_NOT_FIRM" for f in r["bill"]["flags"])
    fc, r = rows(bill(1, buyer={"gstin": None, "name": None}))
    assert any(f["code"] == "BUYER_GSTIN_UNREADABLE" for f in r["bill"]["flags"])


def test_ocr_repaired_buyer_gstin_that_is_not_the_firm_is_doubtful_not_a_verdict():
    b = bill(1, buyer={"gstin": "08CRLCA7343Q1ZX", "name": "x"},
             flags=[{"code": "GSTIN_OCR_REPAIRED", "severity": "info", "msg": "buyer GSTIN read as ..."}])
    _, r = rows(b)
    assert any(f["code"] == "BUYER_GSTIN_DOUBTFUL" for f in r["bill"]["flags"])


def test_buyer_name_match_ignores_form_labels():
    assert V.clean_name("Consignee(Ship to)") is None and V.clean_name("Dispath Doe No") is None
    assert V.name_score("Conignoo(SnnIo) Dem0 Minerals Townsvil", ["Demo Minerals"]) >= 0.85
    fc, _ = rows(bill(1, buyer={"gstin": "08WKTPB2389Q1ZN", "name": "Ram Traders"}))
    assert fc["Buyer name"]["result"] == "warn"
    fc, _ = rows(bill(1, buyer={"gstin": "08WKTPB2389Q1ZN", "name": "Consignee (Ship to)"}))
    assert fc["Buyer name"]["result"] == "na"


def test_supply_type_from_seller_state():
    fc, _ = rows(bill(1, cgst="0.00", sgst="0.00", igst="766.44", round_off="-0.44"))
    assert fc["Supply type"]["result"] == "fail"
    fc, _ = rows(bill(1, seller={"gstin": "27AAPFU0939F1ZV", "name": "X"}))
    assert fc["Supply type"]["result"] == "fail"
    fc, _ = rows(bill(1, seller={"gstin": None, "name": "X"}))
    assert fc["Supply type"]["result"] == "na"


def test_own_sales_bill_and_branch():
    fc, r = rows(bill(1, seller={"gstin": "08WKTPB2389Q1ZN", "name": "Demo Minerals"}))
    assert fc["Own sales bill"]["result"] == "fail"
    branch = "27WKTPB2389Q1Z" + G.check_char("27WKTPB2389Q1Z")
    fc, _ = rows(bill(1, seller={"gstin": branch, "name": "Demo Minerals"}))
    assert fc["Own sales bill"]["result"] == "warn"


@pytest.mark.parametrize("d,code", [("2027-01-10", "FUTURE_DATE"), ("2026-03-20", "OUTSIDE_FY")])
def test_dates(d, code):
    _, r = rows(bill(1, invoice_date=d))
    assert any(f["code"] == code for f in r["bill"]["flags"])


def test_books_and_period():
    firm = dict(FIRM, books_from="2026-10-15", current_period_from="2026-11-01")
    r = V.validate_bill(bill(1), firm, TODAY)
    c = {f["code"] for f in r["bill"]["flags"]}
    assert {"BEFORE_BOOKS", "PERIOD_NOT_COVERED"} <= c


def test_consignee_and_place_of_supply():
    fc, _ = rows(bill(1, consignee={"gstin": "08NWKFT4719H1Z9"}, place_of_supply="Gujarat"))
    assert fc["Consignee"]["result"] == "warn" and fc["Place of supply"]["result"] == "warn"
    fc, _ = rows(bill(1, consignee={"gstin": "08WKTPB2389Q1ZN"}))
    assert fc["Consignee"]["result"] == "ok"


# ---------------------------------------------------------------- triage

def test_auto_ok_needs_every_key_field_confirmed():
    assert V.validate_bill(confirmed(), FIRM, TODAY)["bill"]["triage"] == "auto_ok"
    # one field without a second reading -> needs_review, and it says which
    for change, missing in [({"total_in_words_value": None}, "total"),
                            ({"items": [{"qty": None, "rate": "815.00", "taxable": "4258.38", "gst_rate": "18"}]},
                             "taxable_total"),
                            ({"field_conf": {"invoice_no": 0.7, "invoice_date": 0.99}}, "invoice_no"),
                            ({"field_conf": {"invoice_no": 0.99, "invoice_date": 0.6}}, "invoice_date"),
                            ({"tax_in_words_value": "700.00"}, "tax_in_words")]:
        r = V.validate_bill(confirmed(**change), FIRM, TODAY)["bill"]
        assert r["triage"] == "needs_review", change
        assert f"unconfirmed:{missing}" in r["triage_reasons"], (change, r["triage_reasons"])


def test_auto_ok_accepts_qr_and_ack_date():
    b = confirmed(field_sources=dict(PRINTED_ALL, total="qr", invoice_no="qr", invoice_date="ocr"),
                  total_in_words_value=None, field_conf={}, ack_date="2026-10-12")
    assert V.validate_bill(b, FIRM, TODAY)["bill"]["triage"] == "auto_ok"


def test_any_warning_prevents_auto_ok_and_override_clears_block():
    b = confirmed(flags=[{"code": "HANDWRITTEN", "severity": "warn", "msg": "x"}])
    assert V.validate_bill(b, FIRM, TODAY)["bill"]["triage"] == "needs_review"
    b = confirmed(buyer={"gstin": "08CRLCA7343Q1ZX", "name": "Demo Minerals"})
    assert V.validate_bill(b, FIRM, TODAY)["bill"]["triage"] == "blocked"
    b["overrides"] = {"BUYER_NOT_FIRM": {"note": "branch bill, credit taken there"}}
    assert V.validate_bill(b, FIRM, TODAY)["bill"]["triage"] != "blocked"


def test_validation_flags_are_replaced_not_accumulated():
    b = bill(1, total="5030.00")
    once = V.validate_bill(b, FIRM, TODAY)["bill"]
    twice = V.validate_bill(once, FIRM, TODAY)["bill"]
    assert [f["code"] for f in once["flags"]] == [f["code"] for f in twice["flags"]]


# ---------------------------------------------------------------- session + state integration

def test_run_session_writes_triage_and_system_suggestion(locked):
    sid, *_ = locked
    with State(sid) as st:
        st.import_extraction([bill(1), bill(2, buyer={"gstin": "08WKTPB2389Q1Z5", "name": "Demo Minerals"}),
                              bill(3, duplicate_of="S-001", flags=[{"code": "DUPLICATE", "severity": "block",
                                                                     "msg": "dup"}])], {"pages": 3})
        counts = V.run_session(st, today=TODAY)
        assert sum(counts.values()) == 3 and counts["blocked"] >= 2
        assert st.bill("S-003")["triage"] == "blocked"
        s = st.suggestions(status="pending")
        assert [(x["bill_id"], x["field"], x["value"], x["actor"]) for x in s] == \
            [("S-002", "buyer.gstin", "08WKTPB2389Q1ZN", "system")]
        V.run_session(st, today=TODAY)  # idempotent: no second suggestion
        assert len(st.suggestions(status="pending")) == 1
        assert st.overview()["by_triage"]["blocked"] >= 1
        assert st.checks()["validate"]["ok"]
        ev = [e for e in st.events() if e["action"] == "validated"]
        assert ev and all(e["actor"] == "system" for e in ev)


def test_user_edit_revalidates_in_the_same_revision(locked):
    sid, *_ = locked
    with State(sid) as st:
        st.import_extraction([bill(1, total="5030.00")], {"pages": 1})
        V.run_session(st, today=TODAY)
        b = st.bill("S-001")
        assert b["triage"] == "blocked"
        r = st.edit("S-001", b["rev"], "total", "5024.00", actor="user", note="read from scan")
        nb = st.bill("S-001")
        assert nb["rev"] == r["rev"]  # the user's own change does not make their view stale
        assert "BILL_ARITH_ERROR" not in {f["code"] for f in nb["flags"]}
        assert r["triage"] == nb["triage"]
        assert any(e["action"] == "revalidated" and e["actor"] == "system" for e in st.events())


def test_accepting_the_firm_gstin_suggestion_clears_the_block(locked):
    sid, *_ = locked
    with State(sid) as st:
        st.import_extraction([bill(1, buyer={"gstin": "08WKTPB2389Q1Z5", "name": "Demo Minerals"})], {"pages": 1})
        V.run_session(st, today=TODAY)
        s = st.suggestions(status="pending")[0]
        st.decide_suggestion(s["id"], st.bill("S-001")["rev"], accept=True, actor="user")
        b = st.bill("S-001")
        assert b["buyer"]["gstin"] == "08WKTPB2389Q1ZN"
        assert not any(f["code"].startswith("BUYER_GSTIN") for f in b["flags"] if f["severity"] == "block")


# ---------------------------------------------------------------- PAN holder type, portal status, derived rate

def test_pan_holder_type_list_and_unknown_letter_is_a_warning():
    assert G.pan_holder_type("08WKTPB2389Q1ZN") == ("P", "Individual")
    assert G.pan_holder_type("08NWKFT4719H1Z9")[1].startswith("Firm")
    assert "E" not in G.PAN_HOLDER_TYPES and set(G.PAN_HOLDER_TYPES) == set("PCHFATBLJG")
    odd = "08NWKXT4719H1Z"  # 'X' is not a holder type; make the check digit valid
    odd += G.check_char(odd)
    assert G.is_valid(odd)
    c, r = codes(bill(1, seller={"gstin": odd, "name": "X"}))
    f = next(f for f in r["bill"]["flags"] if f["code"] == "SELLER_PAN_HOLDER_TYPE")
    assert f["severity"] == "warn" and "OCR misread" in f["msg"]


@pytest.mark.parametrize("status,expect_code,severity,row", [
    ({"status_class": "active"}, None, None, "ok"),
    ({"status_class": "cancelled", "cancelled_on": "12/10/2026"}, "SELLER_GSTIN_CANCELLED", "block", "fail"),
    ({"status_class": "cancelled", "cancelled_on": "01/10/2026"}, "SELLER_GSTIN_CANCELLED", "block", "fail"),
    ({"status_class": "cancelled", "cancelled_on": "2026-11-01"}, "SELLER_GSTIN_CANCELLED_LATER", "info", "ok"),
    ({"status_class": "cancelled"}, "SELLER_GSTIN_STATUS", "warn", "warn"),
    ({"status_class": "suspended"}, "SELLER_GSTIN_STATUS", "warn", "warn"),
    ({"status_class": "inactive"}, "SELLER_GSTIN_STATUS", "warn", "warn"),
])
def test_portal_status_mapping(status, expect_code, severity, row):
    # bill dated 2026-10-12: cancelled on the bill date counts as "on or before"
    fc, r = rows(bill(1, seller_status=status))
    assert fc["Seller registration"]["result"] == row
    vf = [f for f in r["bill"]["flags"] if f["code"].startswith("SELLER_GSTIN_")]
    if expect_code:
        assert [(f["code"], f["severity"]) for f in vf] == [(expect_code, severity)]
    else:
        assert not vf
    if severity == "block":
        assert r["bill"]["triage"] == "blocked"


def test_derived_rate_is_never_a_second_reading():
    item = {"qty": "5.225", "rate": "815.00", "taxable": "4258.38", "gst_rate": "18",
            "sources": {"qty": "ocr", "rate": "derived", "taxable": "ocr"}}
    r = V.validate_bill(confirmed(items=[item]), FIRM, TODAY)["bill"]
    assert r["triage"] == "needs_review" and "unconfirmed:taxable_total" in r["triage_reasons"]
    item["sources"]["rate"] = "ocr"
    assert V.validate_bill(confirmed(items=[item]), FIRM, TODAY)["bill"]["triage"] == "auto_ok"


def test_charges_are_inside_the_gst_base():
    # Orbit #675: 3 lines 28,975.00 + cartage 250.00 = 29,225.00; 9% = 2,630.25 each
    lines = [{"qty": "5", "rate": r, "taxable": t, "gst_rate": "18"}
             for r, t in (("1695.00", "8475.00"), ("2100.00", "10500.00"), ("2000.00", "10000.00"))]
    b = bill(1, items=lines, charges=[{"desc": "Cartage", "amount": "250.00"}], taxable_total="29225.00",
             cgst="2630.25", sgst="2630.25", round_off="0.50", total="34486.00")
    c, _ = codes(b)
    assert "BILL_ARITH_ERROR" not in c and "ITEMS_SUM_MISMATCH" not in c
    c, _ = codes(dict(b, charges=[]))
    assert {"BILL_ARITH_ERROR", "ITEMS_SUM_MISMATCH"} <= c


def test_buyer_equal_to_seller_blocks_and_validation_says_unread_after_clearing():
    c, r = codes(bill(1, buyer={"gstin": "08NWKFT4719H1Z9", "name": "Demo Minerals"}))
    assert "BUYER_GSTIN_IS_SELLER" in c and r["bill"]["triage"] == "blocked"
    c, r = codes(bill(1, buyer={"gstin": None, "name": "Demo Minerals"},
                      flags=[{"code": "BUYER_GSTIN_WAS_SELLER", "severity": "warn", "msg": "cleared"}]))
    assert {"BUYER_GSTIN_UNREADABLE", "BUYER_GSTIN_WAS_SELLER"} <= c and r["bill"]["triage"] == "blocked"


def test_discount_column_and_charges_in_qty_rate_checks():
    from tia.validate import arithmetic, line_value
    it = {"desc": "chips", "qty": "30.000", "rate": "815.00", "discount": "2", "taxable": "23961.00", "gst_rate": "5"}
    assert line_value(it) == 2396100
    b = {"items": [it], "charges": [{"desc": "Freight", "amount": "500.00", "gst_rate": "5"}],
         "taxable_total": "24461.00", "cgst": "611.53", "sgst": "611.53", "igst": None, "cess": None,
         "total": "25684.00", "round_off": "-0.06", "field_sources": {}}
    assert [f["code"] for f in arithmetic(b)] == []


def test_stale_gstin_warnings_clear_and_tax_words_are_no_mismatch():
    b = bill(1, flags=[{"code": "SELLER_GSTIN_UNREADABLE", "severity": "warn", "msg": "read as 5E5DFCF062BE12A"},
                       {"code": "BUYER_GSTIN_WAS_SELLER", "severity": "warn", "msg": "cleared"}],
             total_in_words_value="766.44")                       # = CGST + SGST: the tax-in-words line
    codes = [f["code"] for f in V.validate_bill(b, FIRM, TODAY)["bill"]["flags"]]
    assert not {"SELLER_GSTIN_UNREADABLE", "BUYER_GSTIN_WAS_SELLER", "WORDS_MISMATCH"} & set(codes)
    b2 = bill(1, seller={"name": "X", "gstin": "5E5DFCF062BE12A"},
              flags=[{"code": "SELLER_GSTIN_UNREADABLE", "severity": "warn", "msg": "x"}], total_in_words_value="1.00")
    codes = [f["code"] for f in V.validate_bill(b2, FIRM, TODAY)["bill"]["flags"]]
    assert "SELLER_GSTIN_UNREADABLE" in codes and "WORDS_MISMATCH" in codes       # still invalid / real mismatch
