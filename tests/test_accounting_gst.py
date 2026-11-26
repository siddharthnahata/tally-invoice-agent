"""Accounting-invoice GST: ledgers created with GST details, GST details on the voucher line (ledger / voucher)."""
from decimal import Decimal as D

import pytest

from tests.fake_tally import FakeTally
from tia import money
from tia.tally import masters as M
from tia.tally.client import parse
from tia.tally.export import TallySession, voucher_dict
from tia.tally.voucher import Line, LineGst, PurchaseVoucher

SAC = "998719"
LEDGER = "Repairs & Maintenance @18%"


def svc(**kw):
    return M.GstDetails(**({"type_of_supply": "Services", "hsn": SAC, "rate": D("18"),
                            "applicable_from": "20260401"} | kw))


# ------------------------------------------------------------------ masters
def test_gst_ledger_carries_every_gst_detail():
    xml = M.gst_ledger(LEDGER, "Indirect Expenses", svc(), affects_stock=False)
    root = parse(f"<ENVELOPE>{xml}</ENVELOPE>")
    led = root.find("LEDGER")
    assert led.findtext("GSTAPPLICABLE").strip() == "Applicable"
    assert led.findtext("GSTTYPEOFSUPPLY") == "Services" and led.findtext("AFFECTSSTOCK") == "No"
    g = led.find("GSTDETAILS.LIST")
    assert g.findtext("TAXABILITY") == "Taxable" and g.findtext("APPLICABLEFROM") == "20260401"
    rates = {r.findtext("GSTRATEDUTYHEAD"): r.findtext("GSTRATE") for r in g.iter("RATEDETAILS.LIST")}
    assert rates == {"CGST": "9", "SGST/UTGST": "9", "IGST": "18"}
    assert led.find("HSNDETAILS.LIST").findtext("HSNCODE") == SAC


def test_describe_shows_the_user_what_will_be_created():
    rows = dict(M.describe_gst_ledger(LEDGER, "Indirect Expenses", svc(), affects_stock=False))
    assert rows["HSN/SAC"] == SAC and rows["Type of supply"] == "Services"
    assert rows["Rate"] == "IGST 18% (CGST 9% + SGST/UTGST 9%)"
    assert rows["Inventory values are affected"] == "No" and rows["GST applicability"] == "Applicable"
    half = dict(M.describe_gst_ledger("P", "Purchase Accounts",
                                      svc(type_of_supply="Goods", hsn="25210090", rate=D("5")), affects_stock=True))
    assert half["Rate"] == "IGST 5% (CGST 2.5% + SGST/UTGST 2.5%)"


@pytest.mark.parametrize("kw", [
    {"rate": D("17")}, {"hsn": "12345"}, {"hsn": "25210090"},            # not a rate; bad length; goods code
    {"type_of_supply": "Goods", "hsn": "998719"}, {"type_of_supply": "Both"},
    {"taxability": "Exempt"}, {"taxability": "Maybe", "rate": D("0")}])
def test_bad_gst_details_refused(kw):
    with pytest.raises(M.MasterError) as e:
        M.gst_ledger("X", "Indirect Expenses", svc(**kw), affects_stock=False)
    assert e.value.code == "BAD_GST_DETAILS"


def test_exempt_ledger_with_rate_zero_is_fine():
    assert "<TAXABILITY>Exempt</TAXABILITY>" in M.gst_ledger("X", "Indirect Expenses",
                                                             svc(taxability="Exempt", rate=D("0")), affects_stock=False)


def test_plain_purchase_ledger_refused_unless_explicitly_no_gst():
    for parent in ("Purchase Accounts", "Direct Expenses", "Indirect Expenses", "Fixed Assets"):
        with pytest.raises(M.MasterError) as e:
            M.plain_ledger("Purchase X", parent)
        assert e.value.code == "LEDGER_NEEDS_GST_DETAILS"
    assert M.plain_ledger("Round Off", "Indirect Expenses", no_gst=True)
    assert M.plain_ledger("Suspense", "Suspense A/c")


def test_calibration_masters_give_purchase_ledgers_gst_details():
    from tia.tally.calibrate import MASTERS
    for m in MASTERS:
        xml = m.xml("20260401")
        if m.parent == "Purchase Accounts":
            assert "<HSNCODE>25210090</HSNCODE>" in xml and "<GSTRATE>5</GSTRATE>" in xml
            assert "<GSTRATE>2.5</GSTRATE>" in xml


def test_ledger_gst_reads_back_what_was_created(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with FakeTally() as fake:
        ts = TallySession(port=fake.port, timeout=5)
        body = M.gst_ledger(LEDGER, "Indirect Expenses", svc(), affects_stock=False) + \
            M.plain_ledger("No GST", "Indirect Expenses", no_gst=True)
        r = ts.import_xml("t", M.import_envelope("Demo Minerals", "All Masters", body))
        assert r["created"] == 2
        g = ts.ledger_gst("Demo Minerals")
    assert g[LEDGER]["has_details"] and g[LEDGER]["hsn"] == SAC and g[LEDGER]["rates"]["IGST"] == "18"
    assert g[LEDGER]["applicable"] == "Applicable" and g[LEDGER]["type_of_supply"] == "Services"
    assert not g["No GST"]["has_details"] and g["No GST"]["rates"] == {}


# ------------------------------------------------------------------ voucher line
def _acc(source):
    gst = LineGst(source, "Taxable", "Services", SAC, D("18"), ledger=LEDGER if source == "ledger" else "")
    return PurchaseVoucher(date="20261030", voucher_type="Purchase", reference="T/1", party_ledger="Demo Party",
                           party_gstin="08CRLCA7343Q1ZX", party_state="Rajasthan", place_of_supply="Rajasthan",
                           total_paise=money.to_paise("12000.00"),
                           lines=[Line(LEDGER, money.to_paise("10170.00"), gst),
                                  Line("Input CGST", money.to_paise("915.30")),
                                  Line("Input SGST", money.to_paise("915.30")),
                                  Line("Round Off", money.to_paise("-0.60"))])


def _read(xml):
    root = parse(f"<ENVELOPE><BODY><DATA><COLLECTION>{xml}</COLLECTION></DATA></BODY></ENVELOPE>")
    return voucher_dict(next(root.iter("VOUCHER")))


def test_line_gst_from_the_ledger_like_the_screen_voucher():
    xml = _acc("ledger").to_xml()
    v = _read(xml)
    e = {x["ledger"]: x for x in v["entries"]}
    g = e[LEDGER]["gst"]
    assert (g["taxability"], g["type_of_supply"], g["hsn"], g["source"]) == ("Taxable", "Services", SAC, "Ledger")
    assert g["rate_infer"] == "As per Masters/Company"
    assert g["rates"] == {"CGST": "9", "SGST/UTGST": "9", "IGST": "18", "Cess": "0", "State Cess": "0"}
    # as the screen voucher CAL-ACC/004: nature of transaction, ITC and reverse-charge flags are sent
    assert "<GSTOVRDNSTOREDNATURE>&#4; System Inferred</GSTOVRDNSTOREDNATURE>" in xml
    assert "<GSTOVRDNINELIGIBLEITC>&#4; Not Applicable</GSTOVRDNINELIGIBLEITC>" in xml
    assert "<GSTOVRDNISREVCHARGEAPPL>&#4; Not Applicable</GSTOVRDNISREVCHARGEAPPL>" in xml
    assert f"<GSTLEDGERSOURCE>{LEDGER.replace('&', '&amp;')}</GSTLEDGERSOURCE>" in xml
    assert e[LEDGER]["vat_exp_amount"] == "-10170.00" and e["Input CGST"]["vat_exp_amount"] == "-915.30"
    assert e["Round Off"]["vat_exp_amount"] == "0.60" and e["Demo Party"]["vat_exp_amount"] == ""
    assert e["Input CGST"]["gst"]["hsn"] == ""                       # tax lines carry no GST details
    assert sum(x["paise"] for x in v["entries"]) == 0


def test_line_gst_at_voucher_level_has_no_ledger_source():
    xml = _acc("voucher").to_xml()
    g = {x["ledger"]: x for x in _read(xml)["entries"]}[LEDGER]["gst"]
    assert g["source"] == "" and g["rate_infer"] == "Specify Details Here" and g["hsn"] == SAC
    assert "GSTLEDGERSOURCE" not in xml and "HSNSOURCETYPE" not in xml


def test_cal_acc_005_variant_without_screen_fields():
    v = _acc("ledger")
    g = v.lines[0].gst
    v.lines[0] = Line(LEDGER, v.lines[0].dr_paise, LineGst(g.source, g.taxability, g.type_of_supply, g.hsn, g.rate,
                                                           g.ledger, screen_fields=False))
    xml = v.to_xml()
    assert "GSTOVRDNSTOREDNATURE" not in xml and "<GSTRATEDUTYHEAD>Cess" not in xml
    assert "<GSTOVRDNTAXABILITY>Taxable</GSTOVRDNTAXABILITY>" in xml


def test_no_line_gst_no_extra_fields():
    v = _acc("ledger")
    v.lines[0] = Line(LEDGER, v.lines[0].dr_paise)
    xml = v.to_xml()
    assert "VATEXPAMOUNT" not in xml and "GSTOVRDNTAXABILITY" not in xml and "RATEDETAILS" not in xml


def test_acc_calibration_bills_add_up_and_match_the_rate():
    from tia.tally.calibrate_acc import BILLS, LEDGER_TIDS
    assert not BILLS["acc005"].screen_fields and BILLS["acc007"].screen_fields and BILLS["acc006"].screen_fields
    assert LEDGER_TIDS[0] == "acc007"
    for b in BILLS.values():
        ro = money.round_off(b.total, b.taxable, b.cgst, b.sgst)
        assert ro.paise == money.to_paise(b.round_off)
        assert money.pct(money.to_paise(b.taxable), D("9")) == money.to_paise(b.cgst)
    assert {b.source for b in BILLS.values()} == {"ledger", "voucher"}


# ------------------------------------------------------------------ ledger GST gate (accounting invoices)
from tia.tally.voucher import VoucherError, check_ledger_gst, import_xml  # noqa: E402

GST_READY = {"applicable": "Applicable", "has_details": True, "type_of_supply": "Services", "hsn": SAC,
             "rates": {"CGST": "9", "SGST/UTGST": "9", "IGST": "18"}}
NO_GST = {"applicable": "", "has_details": False, "type_of_supply": "", "hsn": "", "rates": {}}
LEDGER_GST = {LEDGER: GST_READY, "Input CGST": NO_GST, "Input SGST": NO_GST, "Round Off": NO_GST}
SETTINGS = {k: {"affects_stock": False} for k in (LEDGER, "Input CGST", "Input SGST", "Round Off", "Demo Party")}


def _code(v, gst=LEDGER_GST):
    with pytest.raises(VoucherError) as e:
        check_ledger_gst(v, gst)
    return e.value.code


def test_gst_ready_ledger_with_screen_fields_passes():
    check_ledger_gst(_acc("ledger"), LEDGER_GST)
    assert import_xml(_acc("ledger"), SETTINGS, bill_has_items=False, ledger_gst=LEDGER_GST)


def test_ledger_with_gst_off_is_refused_with_both_options():
    with pytest.raises(VoucherError) as e:
        check_ledger_gst(_acc("ledger"), {**LEDGER_GST, LEDGER: NO_GST})
    assert e.value.code == "LEDGER_GST_NOT_APPLICABLE"
    assert "GST-ready ledger" in e.value.message and "update this ledger's GST details" in e.value.message
    assert "input tax credit" in e.value.message


def test_gst_applicable_without_own_rate_is_not_calibrated_yet():
    inherited = {**GST_READY, "has_details": False, "hsn": "", "rates": {}}
    assert _code(_acc("ledger"), {**LEDGER_GST, LEDGER: inherited}) == "LEDGER_GST_DETAILS_MISSING"


def test_voucher_level_gst_refused():
    assert _code(_acc("voucher")) == "VOUCHER_LEVEL_GST_UNSUPPORTED"
    v = _acc("ledger")
    g = v.lines[0].gst
    v.lines[0] = Line(LEDGER, v.lines[0].dr_paise, LineGst("ledger", g.taxability, g.type_of_supply, g.hsn, g.rate,
                                                           LEDGER, screen_fields=False))       # CAL-ACC/005 shape
    assert _code(v) == "VOUCHER_LEVEL_GST_UNSUPPORTED"


@pytest.mark.parametrize("change,code", [
    ({"rates": {"IGST": "12"}}, "LEDGER_GST_RATE_MISMATCH"),
    ({"hsn": "998713"}, "LEDGER_HSN_MISMATCH"),
    ({"type_of_supply": "Goods"}, "LEDGER_SUPPLY_MISMATCH"),
])
def test_ledger_must_match_the_bill(change, code):
    assert _code(_acc("ledger"), {**LEDGER_GST, LEDGER: {**GST_READY, **change}}) == code


def test_gst_ledger_line_without_details_and_missing_ledger():
    v = _acc("ledger")
    v.lines[0] = Line(LEDGER, v.lines[0].dr_paise)
    assert _code(v) == "LINE_GST_MISSING"
    assert _code(_acc("ledger"), {k: x for k, x in LEDGER_GST.items() if k != "Round Off"}) == "LEDGER_MISSING"
    with pytest.raises(VoucherError):
        import_xml(_acc("voucher"), SETTINGS, bill_has_items=False, ledger_gst=LEDGER_GST)
