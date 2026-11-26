"""Supplier layout memory: learned from the first bill of a seller the user approved on its own; later bills of
that seller are read at the saved positions too. Agreement spares the AI a re-read, never makes a bill auto_ok."""
import json
from datetime import date

from tests.conftest import bill
from tia import layout
from tia import validate as V
from tia.ocr import Word
from tia.review import needs
from tia.session import session_dir
from tia.state import State

TODAY = date(2026, 11, 24)
FIRM = {"gstin": "08WKTPB2389Q1ZN", "state_code": "08", "company_name": "Demo Minerals",
        "legal_name": "Demo Minerals", "fy_start": "2026-04-01", "books_from": "2026-04-01"}
SELLER = "08NWKFT4719H1Z9"
W, H = 2000, 2800


def page_words(inv_no, day, taxable, cgst, sgst, total, dx=0, dy=0, drop=()):
    """A synthetic scan: header top left/right, one item line, totals block bottom right."""
    def w(t, x0, y0, x1):
        return Word(t, 0.98, x0 + dx, y0 + dy, x1 + dx, y0 + dy + 30)
    out = [w("Invoice", 100, 300, 200), w("No:", 210, 300, 260), w(inv_no, 270, 300, 400),
           w("Date:", 1400, 300, 1480), w(day, 1490, 300, 1650),
           w("cable", 200, 1000, 300), w("85444999", 400, 1000, 560), w(taxable, 1700, 1000, 1850),
           w("Taxable", 1300, 2200, 1420), w("Value", 1430, 2200, 1520), w(taxable, 1700, 2200, 1850),
           w("CGST", 1300, 2250, 1400), w("@9%", 1410, 2250, 1480), w(cgst, 1700, 2250, 1850),
           w("SGST", 1300, 2300, 1400), w("@9%", 1410, 2300, 1480), w(sgst, 1700, 2300, 1850),
           w("Grand", 1300, 2400, 1400), w("Total", 1410, 2400, 1500), w(total, 1700, 2400, 1850)]
    return [x for x in out if x.text not in drop]


def _approve_first(locked, via="dashboard", **kw):
    sid = locked[0]
    layout.save_words(session_dir(sid), 1, W, H, page_words("GST/1301", "12-10-2026", "4,258.00", "383.22",
                                                            "383.22", "5,024.00"))
    with State(sid) as st:
        st.import_extraction([bill(1, **kw)], {"pages": 1})
        V.run_session(st, today=TODAY)
        b = st.bill("S-001")
        return st.approve("S-001", b["rev"], actor="user", via=via)


def test_first_approved_bill_teaches_the_layout(locked):
    r = _approve_first(locked)
    assert r["layout"]["learned"], r
    saved = layout.get(SELLER)
    assert set(saved["fields"]) == {"invoice_no", "invoice_date", "taxable_total", "cgst", "sgst", "total"}
    assert saved["from_bill"] == "S-001" and saved["fields"]["invoice_no"]["page"] == "first"
    # the totals block, not the item line with the same value; CGST and SGST get their own rows
    assert saved["fields"]["taxable_total"]["box"][1] > 0.75
    assert saved["fields"]["cgst"]["box"][1] < saved["fields"]["sgst"]["box"][1]
    with State(locked[0]) as st:
        assert any(e["action"] == "layout_learned" and e["actor"] == "system" for e in st.events())
    # a second approved bill of the same seller does not overwrite it
    assert layout.learn(locked[0], dict(bill(9), id="S-009"))["learned"] is False


def test_bulk_or_overridden_approval_teaches_nothing(locked):
    assert "layout" not in _approve_first(locked, via="bulk")
    assert layout.get(SELLER) is None
    b = dict(bill(1), overrides={"X": {"note": "n"}})
    assert layout.learn(locked[0], b) == {"learned": False, "why": "bill has an overridden ✗: never a layout source"}


def _later_bill(locked, **rec):
    sid = locked[0]
    _approve_first(locked)
    # next bill of the same seller, scanned a little off: shifted 25 px right and 30 px down
    layout.save_words(session_dir(sid), 2, W, H, page_words("GST/1302", "14-10-2026", "5,000.00", "450.00",
                                                            "450.00", "5,900.00", dx=25, dy=30, drop=rec.pop("drop", ())))
    b = bill(2, invoice_no="GST/1302", invoice_date="2026-10-14", taxable_total="5000.00", cgst="450.00",
             sgst="450.00", round_off="0.00", total="5900.00",
             items=[{"desc": "cable", "hsn": "85444999", "taxable": "5000.00", "gst_rate": "18"}],
             field_sources={k: "ocr" for k in ("invoice_no", "invoice_date", "taxable_total", "cgst", "sgst",
                                               "total")})
    b.update(rec)
    return b, layout.apply(b, session_dir(sid))


def test_later_bill_agrees_and_ai_skips_those_fields(locked):
    b, L = _later_bill(locked)
    assert sorted(L["agreed"]) == ["cgst", "invoice_date", "invoice_no", "sgst", "taxable_total", "total"]
    assert L["filled"] == []
    out = V.validate_bill(b, FIRM, TODAY)["bill"]
    assert not [f for f in out["flags"] if f["code"].startswith("LAYOUT_")]
    assert out["triage"] != "auto_ok" or "layout" not in V.PRINTED          # agreement is never a second reading
    assert "layout" not in V.PRINTED
    asked = {n["field"] for n in needs(out)}
    assert not asked & {"invoice_no", "invoice_date", "taxable_total", "cgst", "sgst", "total"}


def test_difference_missing_and_filled_values_are_flagged_for_the_ai(locked):
    b, L = _later_bill(locked, total="5990.00", cgst=None, drop=("450.00",))
    assert L["readings"]["total"] == "5900.00" and b["total"] == "5990.00"      # the parser's value is kept
    assert L["readings"]["cgst"] is None and L["readings"]["sgst"] is None
    out = V.validate_bill(b, FIRM, TODAY)["bill"]
    codes = {(f["code"], f["field"]) for f in out["flags"] if f["code"].startswith("LAYOUT_")}
    assert ("LAYOUT_OCR_DIFFER", "total") in codes
    assert ("LAYOUT_FIELD_NOT_FOUND", "sgst") in codes
    assert out["triage"] in ("needs_review", "blocked")
    asked = {n["field"]: n["why"] for n in needs(out)}
    assert "LAYOUT_OCR_DIFFER" in asked["total"] and "LAYOUT_FIELD_NOT_FOUND" in asked["sgst"]
    # the user types the total from the scan: the flag goes on the next validation
    b2 = dict(out, total="5900.00", field_sources=dict(out["field_sources"], total="user"))
    assert not [f for f in V.validate_bill(b2, FIRM, TODAY)["bill"]["flags"] if f["code"] == "LAYOUT_OCR_DIFFER"]


def test_empty_field_is_filled_from_the_layout_and_flagged(locked):
    b, L = _later_bill(locked, invoice_no=None)
    assert b["invoice_no"] == "GST/1302" and b["field_sources"]["invoice_no"] == "layout"
    out = V.validate_bill(b, FIRM, TODAY)["bill"]
    f = next(f for f in out["flags"] if f["code"] == "LAYOUT_FILLED")
    assert f["field"] == "invoice_no" and f["severity"] == "warn" and out["triage"] != "auto_ok"
    assert "invoice_no" in {n["field"] for n in needs(out)}


def test_other_seller_is_not_read_with_this_layout(locked):
    _approve_first(locked)
    b = bill(3, seller={"name": "Someone Else", "gstin": "08VRMPK5307W1Z8"})
    assert layout.apply(b, session_dir(locked[0])) is None and "layout" not in b


def test_cli_layout_list_and_forget_needs_confirm(locked, capsys):
    from tia import cli
    _approve_first(locked)
    cli.main(["layout", "list"])
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 1 and out["suppliers"][0]["gstin"] == SELLER
    cli.main(["layout", "forget", "--supplier", SELLER])
    assert json.loads(capsys.readouterr().out)["code"] == "CONFIRM_REQUIRED" and layout.get(SELLER)
    cli.main(["layout", "forget", "--supplier", SELLER, "--confirm"])
    assert layout.get(SELLER) is None
