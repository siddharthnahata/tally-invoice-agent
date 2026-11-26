import socket

import pytest

from tests.fake_tally import FakeTally
from tia import money
from tia.tally import client as C
from tia.tally import masters as M
from tia.tally.export import parse_import_response, redact_other_companies
from tia.tally.voucher import Line, PurchaseVoucher


def test_xml_escape_keeps_spaces_and_parentheses():
    assert C.xml_escape("A  &  B (2026-27) <x> \"q\" 'a'") == \
        "A  &amp;  B (2026-27) &lt;x&gt; &quot;q&quot; &apos;a&apos;"


def test_collection_names_are_namespaced_and_unique_per_definition():
    a, xa = C.export_collection("Ledgers", "Ledger", fetch=["NAME"])
    b, xb = C.export_collection("Ledgers", "Ledger", fetch=["NAME", "PARENT"])
    a2, _ = C.export_collection("Ledgers", "Ledger", fetch=["NAME"])
    assert a.startswith("TIA Ledgers ") and a != b and a == a2
    assert "List of" not in xa and "REPORTNAME" not in xa


def test_export_envelope_filter_dates_company():
    name, xml = C.export_collection("Purchase Vouchers", "Voucher", fetch=["DATE"],
                                    filters={"IsPurchase": "$$IsPurchase:$VoucherTypeName"},
                                    company="A  & B (1)", from_date="20261001", to_date="20261031")
    assert "<SVCURRENTCOMPANY>A  &amp; B (1)</SVCURRENTCOMPANY>" in xml
    assert '<SVFROMDATE TYPE="Date">20261001</SVFROMDATE>' in xml
    assert '<SYSTEM TYPE="Formulae"' in xml and "$$IsPurchase:$VoucherTypeName" in xml
    assert "<TALLYREQUEST>Export</TALLYREQUEST>" in xml


def test_read_only_refuses_imports():
    r = C.fetch_tally_xml(M.import_envelope("X", "Vouchers", ""), port=1, read_only=True)
    assert r == {"ok": False, "kind": "refused", "error": "read-only mode: only Export requests are allowed"}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_fetch_never_raises_when_tally_is_down(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    r = C.fetch_tally_xml("<ENVELOPE/>", port=_free_port(), timeout=2, retries=1)
    # Windows retries SYNs to a closed local port, so this can surface as a timeout.
    assert r["ok"] is False and r["kind"] in ("unreachable", "timeout")
    assert C.ping(port=_free_port(), timeout=1)["ok"] is False
    assert list((tmp_path / "logs").glob("tally_*.xml.log"))


def test_fetch_and_log_masks(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with FakeTally() as fake:
        r = C.fetch_tally_xml(C.export_collection("Companies", "Company", fetch=["NAME"])[1], port=fake.port)
        assert r["ok"] and "Demo Minerals" in r["text"]
        assert C.ping(port=fake.port)["text"] == "<RESPONSE>TallyPrime Server is Running</RESPONSE>"


def test_mask_sensitive():
    x = ('<LEDGER NAME="HDFC A/c 50100123456789"><BANKACCOUNTNUMBER>50100123456789</BANKACCOUNTNUMBER>'
         '<IFSCODE>HDFC0001234</IFSCODE><NARRATION>paid from 50100123456789 on 2026</NARRATION>'
         '<AMOUNT>-123456789.00</AMOUNT><GSTIN>08WKTPB2389Q1ZN</GSTIN></LEDGER>')
    m = C.mask_sensitive(x)
    assert "50100123456789" not in m and "**********6789" in m
    assert "HDFC0001234" not in m
    assert "<AMOUNT>-123456789.00</AMOUNT>" in m and "08WKTPB2389Q1ZN" in m
    assert C.mask_sensitive(m) == m


def test_sanitize_decode_and_errors():
    assert C.parse("<A>&#4; Primary</A>").text == " Primary"
    assert C.parse("<A>") is None
    assert C.decode("<A>x</A>".encode("utf-16")) == "<A>x</A>"
    assert C.decode(b"\xef\xbb\xbf<A/>") == "<A/>"
    assert C.tally_error("<RESPONSE><LINEERROR>Ledger 'X' does not exist!</LINEERROR></RESPONSE>") == \
        "Ledger 'X' does not exist!"
    assert C.tally_error("<ENVELOPE><HEADER><STATUS>0</STATUS></HEADER><BODY><DATA>bad</DATA></BODY></ENVELOPE>") == "bad"
    assert C.tally_error("<RESPONSE>Unknown Request, cannot be processed</RESPONSE>").startswith("Unknown Request")
    assert C.tally_error("<ENVELOPE><HEADER><STATUS>1</STATUS></HEADER></ENVELOPE>") is None


def test_parse_import_response():
    ok = parse_import_response("<RESPONSE><CREATED>1</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS>"
                               "<EXCEPTIONS>0</EXCEPTIONS><LASTVCHID>7</LASTVCHID></RESPONSE>")
    assert ok["ok"] and ok["created"] == 1 and ok["lastvchid"] == 7
    bad = parse_import_response("<RESPONSE><LINEERROR>Voucher totals do not match!</LINEERROR>"
                                "<CREATED>0</CREATED><ERRORS>1</ERRORS></RESPONSE>")
    assert not bad["ok"] and bad["line_errors"] == ["Voucher totals do not match!"]
    # Exact shape returned by live TallyPrime for a missing ledger: ERRORS=0, EXCEPTIONS=1.
    live = parse_import_response("<RESPONSE><LINEERROR>Ledger &apos;X&apos; does not exist!</LINEERROR>"
                                 "<CREATED>0</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS>"
                                 "<EXCEPTIONS>1</EXCEPTIONS></RESPONSE>")
    assert not live["ok"] and live["errors"] == 0 and live["exceptions"] == 1
    assert live["line_errors"] == ["Ledger 'X' does not exist!"]


def test_redact_other_companies():
    x = '<COMPANY NAME="A"><X>1</X></COMPANY><COMPANY NAME="B &amp; C"><X>2</X></COMPANY>'
    assert redact_other_companies(x, "B & C") == '<!-- other company redacted --><COMPANY NAME="B &amp; C"><X>2</X></COMPANY>'


def _v(round_off=-40, total=2789600):
    return PurchaseVoucher(date="20261025", voucher_type="Purchase", reference="2359/26-27",
                           party_ledger="Kestrel Chemicals Pvt Ltd", party_gstin="08CRLCA7343Q1ZX",
                           party_state="Rajasthan", place_of_supply="Rajasthan", total_paise=total,
                           lines=[Line("Purchase @5% Local", 2656800), Line("Input CGST", 66420),
                                  Line("Input SGST", 66420), Line("Input IGST", 0), Line("Round Off", round_off)],
                           company_gstin="08WKTPB2389Q1ZN", company_state="Rajasthan",
                           company_registration="Rajasthan Registration")


def test_voucher_signs_and_balance():
    v = _v()
    xml = v.to_xml()
    assert "<REFERENCE>2359/26-27</REFERENCE>" in xml and "VOUCHERNUMBER" not in xml
    assert ("<LEDGERNAME>Kestrel Chemicals Pvt Ltd</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>"
            "<ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>27896.00</AMOUNT>") in xml
    assert "<ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><ISPARTYLEDGER>No</ISPARTYLEDGER><AMOUNT>-26568.00</AMOUNT>" in xml
    assert ("<LEDGERNAME>Round Off</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>"
            "<ISPARTYLEDGER>No</ISPARTYLEDGER><AMOUNT>0.40</AMOUNT>") in xml
    assert "Input IGST" not in xml                     # zero lines are dropped
    assert "<BILLTYPE>New Ref</BILLTYPE>" in xml
    assert 'TAXREGISTRATION="08WKTPB2389Q1ZN">Rajasthan Registration</GSTREGISTRATION>' in xml
    assert sum(l.amount_paise for l in v.all_lines()) == 0


def test_unbalanced_voucher_is_refused():
    with pytest.raises(money.UnbalancedVoucher):
        _v(round_off=-41).to_xml()


def test_masters_xml():
    p = M.party_ledger("A & B", "08CRLCA7343Q1ZX", "Rajasthan", applicable_from="20260401")
    assert "<GSTIN>08CRLCA7343Q1ZX</GSTIN>" in p and "<NAME>A &amp; B</NAME>" in p
    assert "<STATE>Rajasthan</STATE>" in p and "<ISBILLWISEON>Yes</ISBILLWISEON>" in p
    assert "<GSTDUTYHEAD>SGST/UTGST</GSTDUTYHEAD>" in M.tax_ledger("Input SGST", "SGST/UTGST")
    with pytest.raises(ValueError):
        M.tax_ledger("X", "Central Tax")
    env = M.import_envelope("Demo Minerals", "All Masters", p)
    assert "<TALLYREQUEST>Import Data</TALLYREQUEST>" in env and "<SVCURRENTCOMPANY>Demo Minerals<" in env
