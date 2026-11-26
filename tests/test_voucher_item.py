"""Item-invoice vouchers, the ledger-only block, the additional-expense ledger, inventory profile fields."""
from decimal import Decimal as D

import pytest

from tests.fake_tally import FakeTally
from tia import money
from tia.session import build_profile
from tia.tally.export import TallySession, voucher_dict
from tia.tally.client import parse
from tia.tally.masters import additional_expense_ledger
from tia.tally.voucher import (ItemPurchaseVoucher, Line, PurchaseVoucher, StockLine, VoucherError, check_mode,
                               import_xml)

ITEM, LEDGER = "Lime Stone Chips", "Purchase @5% Local"
SETTINGS = {
    LEDGER: {"affects_stock": True}, "Purchase Expenses": {"affects_stock": False},
    "Freight Inward": {"affects_stock": False}, "Input CGST": {"affects_stock": False},
    "Input SGST": {"affects_stock": False}, "Round Off": {"affects_stock": False},
    "Demo Party": {"affects_stock": False},
}


def item_voucher(ref="T/1", qty="30.000", disc="2", value="23961.00", freight="500.00",
                 cgst="611.53", sgst="611.53", ro="-0.06", total="25684.00", ledger=LEDGER):
    lines = ([Line("Freight Inward", money.to_paise(freight))] if freight else []) + [
        Line("Input CGST", money.to_paise(cgst)), Line("Input SGST", money.to_paise(sgst)),
        Line("Round Off", money.to_paise(ro))]
    return ItemPurchaseVoucher(
        date="20261026", voucher_type="Purchase", reference=ref, party_ledger="Demo Party",
        party_gstin="08CRLCA7343Q1ZX", party_state="Rajasthan", place_of_supply="Rajasthan",
        total_paise=money.to_paise(total), lines=lines,
        stock=[StockLine(ITEM, D(qty), "MT", D("815.00"), money.to_paise(value), "Main", ledger,
                         D(disc) if disc else None)])


def test_item_voucher_xml_discount_column_freight_and_signs():
    xml = import_xml(item_voucher(), SETTINGS, bill_has_items=True)
    root = parse(f"<ENVELOPE><BODY><DATA><COLLECTION>{xml}</COLLECTION></DATA></BODY></ENVELOPE>")
    v = voucher_dict(next(root.iter("VOUCHER")))
    assert v["mode"] == "Item Invoice"
    (inv,) = v["inventory"]
    assert inv["item"] == ITEM and inv["rate"] == "815.00/MT"      # rate as printed, not net of discount
    assert inv["discount"] == "2" and inv["amount"] == "-23961.00"  # discount in the column
    assert inv["isdeemedpositive"] == "Yes" and inv["billed_qty"].strip() == "30.000 MT"
    assert inv["batches"][0]["godown"] == "Main" and inv["accounts"][0]["ledger"] == LEDGER
    lines = {e["ledger"]: (e["paise"], e["isdeemedpositive"]) for e in v["entries"]}
    assert lines["Freight Inward"] == (-50000, "Yes")               # own line, debit
    assert lines["Demo Party"] == (2568400, "No")                   # credit
    assert lines["Round Off"] == (6, "No")                          # -0.06 is a credit
    assert sum(e["paise"] for e in v["entries"]) + inv["paise"] == 0


def test_calibration_figures_add_up_to_the_paisa():
    v1 = item_voucher("CAL-ITEM/001", "29.520", None, "24058.80", None, "601.47", "601.47", "0.26", "25262.00")
    v1.check_balanced()
    assert money.pct(money.to_paise("24461.00"), "2.5") == 61153    # tax on item value + freight
    item_voucher().check_balanced()


def test_item_line_value_must_match_qty_rate_discount():
    with pytest.raises(VoucherError) as e:
        item_voucher(value="24450.00", total="26173.00").to_xml()   # discount baked out
    assert e.value.code == "ITEM_VALUE_MISMATCH"
    with pytest.raises(VoucherError) as e:
        item_voucher(qty="30.0001").to_xml()
    assert e.value.code == "QTY_DECIMALS"


def test_unbalanced_item_voucher_refused():
    with pytest.raises(money.UnbalancedVoucher):
        item_voucher(total="25684.01").to_xml()


def _ledger_only(**kw):
    v = item_voucher()
    return PurchaseVoucher(date=v.date, voucher_type="Purchase", reference="T/NEG", party_ledger="Demo Party",
                           party_gstin=v.party_gstin, party_state="Rajasthan", place_of_supply="Rajasthan",
                           total_paise=v.total_paise, lines=[Line(kw.get("ledger", LEDGER), 2396100)] + v.lines)


def test_item_bill_as_ledger_only_is_blocked_before_tally():
    with pytest.raises(VoucherError) as e:
        import_xml(_ledger_only(), SETTINGS, bill_has_items=True)
    assert e.value.code == "ITEM_BILL_AS_LEDGER_ONLY"
    with pytest.raises(VoucherError) as e:          # items lost on the way: the ledger still refuses it
        import_xml(_ledger_only(), SETTINGS, bill_has_items=False)
    assert e.value.code == "LEDGER_AFFECTS_STOCK"
    # a services/expense bill into a ledger that does not affect inventory is fine
    assert import_xml(_ledger_only(ledger="Purchase Expenses"), SETTINGS, bill_has_items=False)


def test_item_mode_ledger_checks():
    with pytest.raises(VoucherError) as e:
        check_mode(item_voucher(ledger="Purchase Expenses"), SETTINGS, bill_has_items=True)
    assert e.value.code == "LEDGER_NOT_INVENTORY"
    with pytest.raises(VoucherError) as e:
        check_mode(item_voucher(), {k: v for k, v in SETTINGS.items() if k != "Freight Inward"}, bill_has_items=True)
    assert e.value.code == "LEDGER_MISSING"
    v = item_voucher()
    v.lines.insert(0, Line(LEDGER, 0))
    with pytest.raises(VoucherError) as e:
        check_mode(v, SETTINGS, bill_has_items=True)
    assert e.value.code == "LEDGER_AFFECTS_STOCK"


def test_additional_expense_ledger_settings():
    xml = additional_expense_ledger("Freight Inward")
    assert "<PARENT>Direct Expenses</PARENT>" in xml
    assert "<GSTAPPLICABLE>&#4; Not Applicable</GSTAPPLICABLE>" in xml   # Tally help: fixed, not taxed twice
    assert "<APPROPRIATEFOR>GST</APPROPRIATEFOR>" in xml
    assert "<GSTAPPROPRIATETO>Goods</GSTAPPROPRIATETO>" in xml
    assert "<EXCISEALLOCTYPE>Based on Value</EXCISEALLOCTYPE>" in xml
    assert "<AFFECTSSTOCK>No</AFFECTSSTOCK>" in xml and "<ISCOSTCENTRESON>No</ISCOSTCENTRESON>" in xml
    assert "HSN" not in xml and "GSTRATE" not in xml
    with pytest.raises(ValueError):
        additional_expense_ledger("X", method="Equal")


def test_profile_records_inventory_features(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    comp = {"name": "Demo Minerals", "guid": "5a3e0c1d-0000-4000-8000-00000000d3e0", "gstin": "08WKTPB2389Q1ZN",
            "state": "Rajasthan", "books_from": "20260401", "godowns": ["Main Location", "Main"],
            "features": {"ISINVENTORYON": "Yes", "ISINTEGRATED": "Yes", "ISDISCOUNTSON": "Yes",
                         "ISCOSTCENTRESON": "No", "ISBILLWISEON": "Yes", "ISBATCHWISEON": "No"}}
    with FakeTally(companies=[comp]) as fake:
        f = build_profile(TallySession(port=fake.port, timeout=5), "Demo Minerals")["fields"]
    assert f["inventory_on"] == {"value": True, "source": "tally"}
    assert f["discount_column_on"]["value"] is True and f["cost_centres_on"]["value"] is False
    assert f["godowns"]["value"] == ["Main Location", "Main"]
    assert f["receipt_note_types"]["value"] == []


def test_profile_without_inventory_reports_none(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with FakeTally() as fake:
        f = build_profile(TallySession(port=fake.port, timeout=5), "Demo Minerals")["fields"]
    assert f["inventory_on"]["value"] is None and f["godowns"]["value"] == []


# ------------------------------------------------------------------ charges inside the GST base
APPROPRIATED = {**SETTINGS, "Freight Inward": {"affects_stock": False, "appropriate_for": "GST",
                                               "appropriate_to": "Goods", "method": "Based on Value"}}


def _parsed(xml):
    root = parse(f"<ENVELOPE><BODY><DATA><COLLECTION>{xml}</COLLECTION></DATA></BODY></ENVELOPE>")
    return voucher_dict(next(root.iter("VOUCHER")))


def test_charge_line_carries_the_ledger_appropriation_like_the_screen_voucher():
    v = _parsed(import_xml(item_voucher(), APPROPRIATED, bill_has_items=True))
    e = {x["ledger"]: x for x in v["entries"]}
    f = e["Freight Inward"]
    assert (f["appropriate_for"], f["appropriate_to"], f["method"]) == ("GST", "Goods", "Based on Value")
    assert f["vat_exp_amount"] == "-500.00"
    assert e["Input CGST"]["vat_exp_amount"] == "-611.53" and e["Input SGST"]["vat_exp_amount"] == "-611.53"
    assert e["Round Off"]["vat_exp_amount"] == "0.06"
    assert e["Demo Party"]["vat_exp_amount"] == ""                       # never on the party line
    assert not e["Input CGST"]["appropriate_for"]                         # only the charge line is appropriated
    assert sum(x["paise"] for x in v["entries"]) + v["inventory"][0]["paise"] == 0


def test_no_appropriated_charge_no_extra_fields():
    xml = import_xml(item_voucher(), SETTINGS, bill_has_items=True)
    assert "APPROPRIATEFOR" not in xml and "VATEXPAMOUNT" not in xml
    xml = import_xml(item_voucher(freight=None, cgst="599.03", sgst="599.03", ro="-0.06", total="25159.00"),
                     APPROPRIATED, bill_has_items=True)
    assert "APPROPRIATEFOR" not in xml and "VATEXPAMOUNT" not in xml       # ledger exists but not on this bill
    not_applicable = {**SETTINGS, "Freight Inward": {"affects_stock": False, "appropriate_for": "\x04 Not Applicable"}}
    assert "APPROPRIATEFOR" not in import_xml(item_voucher(), not_applicable, bill_has_items=True)


def test_incomplete_appropriation_refused():
    bad = {**APPROPRIATED, "Freight Inward": {**APPROPRIATED["Freight Inward"], "method": "", "addl_alloc_type": ""}}
    with pytest.raises(VoucherError) as e:
        import_xml(item_voucher(), bad, bill_has_items=True)
    assert e.value.code == "APPROPRIATION_INCOMPLETE"
    alt = {**APPROPRIATED, "Freight Inward": {**APPROPRIATED["Freight Inward"], "method": "",
                                              "addl_alloc_type": "Based on Quantity"}}
    assert "<EXCISEALLOCTYPE>Based on Quantity</EXCISEALLOCTYPE>" in import_xml(item_voucher(), alt, bill_has_items=True)


def test_accounting_invoice_never_sends_appropriation():
    xml = import_xml(_ledger_only(ledger="Purchase Expenses"), APPROPRIATED, bill_has_items=False)
    assert "APPROPRIATEFOR" not in xml and "VATEXPAMOUNT" not in xml


def test_gst_status_parsed_from_voucher_export():
    xml = ('<VOUCHER><REFERENCE>X</REFERENCE><VCHGSTSTATUSISINCLUDED>No</VCHGSTSTATUSISINCLUDED>'
           '<VCHGSTSTATUSISUNCERTAIN>Yes</VCHGSTSTATUSISUNCERTAIN></VOUCHER>')
    assert _parsed(xml)["gst_status"] == {"included": "No", "uncertain": "Yes", "excluded": "", "applicable": ""}


def test_charges_result_needs_the_users_tax_analysis_row():
    from tia.tally.calibrate_item import TAXABLE_ROW, ItemCalibration
    cal = ItemCalibration.__new__(ItemCalibration)
    rows = ["7 screen voucher CAL-ITEM/004 present", "3 item005 import response", "3 item005 Tally GST status",
            "7 freight appropriation same as screen voucher", "7 GST status same as screen voucher"]
    cal.state = {"rows": [{"test": r, "pass": True} for r in rows]}
    res = cal.charges_result()
    assert not res["passed"] and res["missing"] == [TAXABLE_ROW]
    cal.state["rows"].append({"test": TAXABLE_ROW, "pass": False})
    assert cal.charges_result()["failed"] == [TAXABLE_ROW]
    cal.state["rows"][-1]["pass"] = True
    res = cal.charges_result()
    assert res["passed"] and "APPROPRIATEFOR" in res["convention"]
