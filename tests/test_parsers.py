"""Parser tests on synthetic OCR word lists (no OCR engine needed)."""
import pytest

from tia.ocr import Word, lines
from tia.parsers import generic, tally_einvoice
from tia.parsers.common import amounts_in, num, page_marker, parse_date
from tests.conftest import DEMO_TEMPLATE
from tia.parsers import registry
from tia.parsers.registry import apply_qr, parse_page
from decimal import Decimal


def words_from(lines_xy, conf=0.95, h=24, cw=13):
    """(x, y, text) lines -> Word per whitespace token, like an OCR engine would return."""
    out = []
    for x, y, text in lines_xy:
        cx = x
        for tok in text.split():
            out.append(Word(tok, conf, cx, y, cx + cw * len(tok), y + h))
            cx += cw * (len(tok) + 1)
    return out


GENERIC = [
    (80, 80, "TAX INVOICE"), (80, 160, "Nova Electric Stores"), (80, 260, "GSTIN: 08NWKFT4719H1Z9"),
    (80, 380, "Bill To:"), (80, 430, "Demo Minerals"), (80, 480, "GSTIN: 08WKTPB2389Q1ZN"),
    (900, 380, "Invoice No: GST/1308"), (900, 430, "Dated: 12-10-2026"),
    (900, 900, "Taxable Value 4,258.00"), (900, 960, "CGST @9% 383.22"), (900, 1020, "SGST @9% 383.22"),
    (900, 1080, "Round Off -0.44"), (900, 1140, "Grand Total 5,024.00"),
    (80, 1260, "Rupees Five Thousand Twenty Four Only"),
]


def test_num_accepts_amounts_only():
    assert num("27,896.00") == Decimal("27896.00")
    assert num("1.328,40") == Decimal("1328.40")
    assert num("(0.40)") == Decimal("-0.40") and num("-0.44") == Decimal("-0.44")
    assert num("₹5,024.00") == Decimal("5024.00")
    assert num("2O.5O") == Decimal("20.50")      # OCR O -> 0
    for bad in ("2026", "18%", "12-10-2026", "abc", "25210090", "9.5%"):
        assert num(bad) is None
    assert amounts_in("CGST @9% 383.22") == [Decimal("383.22")]


def test_parse_date_variants():
    assert parse_date("Dated: 08-Oct-26") == "2026-10-08"
    assert parse_date("8 0ct 2026") == "2026-10-08"
    assert parse_date("08/10/2026") == "2026-10-08"
    assert parse_date("08.10.26") == "2026-10-08"
    assert parse_date("31/02/2026") is None
    assert parse_date("01/01/1999") is None


def test_page_marker():
    assert page_marker("Page 2 of 2")["n"] == 2
    assert page_marker("(Page 2)")["n"] == 2
    assert page_marker("continued on next page")["continued"] is True
    assert page_marker("nothing")["n"] is None


def test_lines_groups_by_row():
    ws = words_from([(10, 10, "a b"), (10, 60, "c")])
    assert [[w.text for w in r] for r in lines(ws)] == [["a", "b"], ["c"]]


def test_generic_reads_printed_values_only():
    r = generic.parse(words_from(GENERIC), page_height=2339)
    f = r["fields"]
    assert f["seller"]["gstin"] == "08NWKFT4719H1Z9" and f["buyer"]["gstin"] == "08WKTPB2389Q1ZN"
    assert f["seller"]["name"] == "Nova Electric Stores" and f["buyer"]["name"] == "Demo Minerals"
    assert f["invoice_no"] == "GST/1308" and f["invoice_date"] == "2026-10-12"
    assert (f["taxable_total"], f["cgst"], f["sgst"], f["round_off"], f["total"]) == \
        ("4258.00", "383.22", "383.22", "-0.44", "5024.00")
    assert f["total_in_words_value"] == "5024.00"
    assert f["items"][0]["gst_rate"] == "18"
    assert all(v == "ocr" for k, v in r["field_sources"].items())
    assert r["has_totals"]


def test_generic_missing_tax_is_not_computed():
    ws = words_from([l for l in GENERIC if "CGST" not in l[2]])
    f = generic.parse(ws, page_height=2339)["fields"]
    assert "cgst" not in f  # never filled in by arithmetic


def test_generic_unrepairable_gstin_kept_and_flagged():
    ws = words_from([(80, 260, "GSTIN: 08NWKFT4719H1Z7"), (80, 380, "Bill To:"), (80, 480, "GSTIN: 08WKTPB2389Q1ZN")])
    r = generic.parse(ws, page_height=2339)
    assert r["fields"]["seller"]["gstin"] == "08NWKFT4719H1Z7"   # not "fixed"
    assert any(x["code"] == "SELLER_GSTIN_UNREADABLE" for x in r["flags"])


def test_generic_ocr_repair_is_flagged():
    ws = words_from([(80, 260, "GSTIN: O8NWKFT47I9H1Z9")])
    r = generic.parse(ws, page_height=2339)
    assert r["fields"]["seller"]["gstin"] == "08NWKFT4719H1Z9"
    assert any(x["code"] == "GSTIN_OCR_REPAIRED" for x in r["flags"])


def test_generic_low_confidence_is_handwritten():
    r = generic.parse(words_from(GENERIC, conf=0.6), page_height=2339)
    assert any(x["code"] == "HANDWRITTEN" for x in r["flags"])
    assert any(x["code"] == "NO_TEXT" for x in generic.parse([], page_height=100)["flags"])


KESTREL = DEMO_TEMPLATE


def kestrel_words(cgst_printed=True, total_printed=True, words=True, total="22,932.00",
                total_words="Twenty Two Thousand Nine Hundred Thirty Two"):
    L = [(60, 40, "KESTREL CHEMICALS PVT LTD"), (60, 90, "GSTIN/UIN: 08CRLCA7343Q1ZX"),
         (60, 200, "Ack No. 112625600123456"), (60, 240, "Ack Date 08-Oct-26"),
         (1300, 300, "Invoice No. 2189/26-27"), (1350, 360, "08-Oct-26"),
         (60, 500, "Consignee GSTIN/UIN: 08WKTPB2389Q1ZN"), (60, 600, "Buyer GSTIN/UIN: 08WKTPB2389Q1ZN"),
         (60, 800, "1 Lime Stone Chips (Loose) 25210090 21.840 MT 1,000.00 21,840.00"),
         (900, 900, "OUTPUT CGST 2.5%" + (" 546.00" if cgst_printed else "")),
         (900, 950, "OUTPUT SGST 2.5%" + (" 546.00" if cgst_printed else "")),
         (900, 1000, "ROUND OFF 0.00"),
         (900, 1050, "Total" + (f" {total}" if total_printed else "")),
         (900, 1600, "Bottom")]
    if words:
        L += [(60, 1100, f"INR {total_words} Only"),
              (60, 1200, "Tax Amount (in words) : INR One Thousand Ninety Two Only")]
    return words_from(L)


def test_einvoice_template_selects_printed_numbers():
    r = tally_einvoice.parse(kestrel_words(), KESTREL)
    f, src = r["fields"], r["field_sources"]
    assert f["invoice_no"] == "2189/26-27"
    assert f["invoice_date"] == "2026-10-08"
    assert f["ack_no"] == "112625600123456"
    assert f["buyer"]["gstin"] == "08WKTPB2389Q1ZN"
    assert (f["taxable_total"], f["cgst"], f["sgst"], f["round_off"], f["total"]) == \
        ("21840.00", "546.00", "546.00", "0.00", "22932.00")
    assert src["cgst"] == "ocr" and src["total"] == "ocr"
    it = f["items"][0]
    assert (it["qty"], it["rate"], it["hsn"], it["desc"]) == ("21.840", "1000.00", "25210090", "Lime Stone Chips (Loose)")
    assert not any(x["code"] == "AMOUNT_INFERRED" for x in r["flags"])


def test_einvoice_printed_total_wins_over_own_rounding():
    # bill's own maths is off by Rs 2: record the printed total, round-off carries the difference
    r = tally_einvoice.parse(kestrel_words(total="22,934.00",
                                         total_words="Twenty Two Thousand Nine Hundred Thirty Four"), KESTREL)
    assert r["fields"]["total"] == "22934.00" and r["field_sources"]["total"] == "ocr"
    assert r["fields"]["round_off"] == "2.00" and r["fields"]["cgst"] == "546.00"


def test_einvoice_unprinted_amounts_are_marked_inferred():
    r = tally_einvoice.parse(kestrel_words(cgst_printed=False, total_printed=False, words=False), KESTREL)
    assert r["field_sources"]["cgst"] == "inferred" and r["field_sources"]["total"] == "inferred"
    assert any(x["code"] == "AMOUNT_INFERRED" for x in r["flags"])


def test_einvoice_words_confirm_when_numbers_missing():
    r = tally_einvoice.parse(kestrel_words(cgst_printed=False, total_printed=False), KESTREL)
    assert r["field_sources"]["cgst"] == "words" and r["field_sources"]["total"] == "words"


def test_registry_routes_by_seller_pan_and_qr_wins():
    r = parse_page(kestrel_words(), None, 1800)
    assert r["parser"] == "tally_einvoice:kestrel"
    q = {"seller_gstin": "08CRLCA7343Q1ZX", "buyer_gstin": "08WKTPB2389Q1ZN", "invoice_no": "2189/26-27",
         "invoice_date": "2026-10-08", "irn": "f" * 64, "total": "22935.00", "doc_type": "INV"}
    r = parse_page(kestrel_words(), q, 1800)
    assert r["fields"]["total"] == "22935.00" and r["field_sources"]["total"] == "qr"
    assert r["fields"]["round_off"] == "3.00"  # 22935 - 21840 - 1092  # re-derived from printed components
    assert any(x["code"] == "QR_OCR_DIFFER" for x in r["flags"])
    assert parse_page(words_from(GENERIC), None, 2339)["parser"] == "generic"


def test_apply_qr_on_empty_page():
    res = {"fields": {}, "field_sources": {}, "flags": []}
    apply_qr(res, {"seller_gstin": "08CRLCA7343Q1ZX", "invoice_no": "1/26-27"})
    assert res["fields"]["seller"]["gstin"] == "08CRLCA7343Q1ZX" and res["field_sources"]["invoice_no"] == "qr"


# ---- shapes seen from real RapidOCR: phrase boxes with spaces dropped
from tia.parsers.common import gstin_candidates, spaced  # noqa: E402

PHRASES = [(80, 80, "TAXINVOICE"), (80, 160, "NovaElectricStores"), (80, 260, "GSTIN:08NWKFT4719H1Z9"),
           (79, 380, "Bill To:"), (900, 380, "InvoiceNo:GST/1308"), (79, 430, "Demo Minerals"),
           (901, 430, "Dated:12-10-2026"), (79, 480, "GSTIN:08WKTPB2389Q1ZN"),
           (901, 880, "Sub Total 4,258.00"), (901, 900, "TaxableValue4,258.00"), (901, 960, "CGST@9%383.22"),
           (901, 1020, "SGST@9%383.22"), (901, 1080, "Round Off-0.44"), (900, 1140, "GrandTotal5,024.00")]


def phrase_words(lines_xy):
    return [Word(t, 0.98, x, y, x + 14 * len(t), y + 32) for x, y, t in lines_xy]


def test_spaced():
    assert spaced("TaxableValue4,258.00") == "Taxable Value 4,258.00"
    assert spaced("CGST@9%383.22") == "CGST@9% 383.22"
    assert spaced("Round Off-0.44") == "Round Off -0.44"
    assert spaced("INV123 08NWKFT4719H1Z9") == "INV123 08NWKFT4719H1Z9"


def test_gstin_spotting_overlap_and_noise():
    ws = phrase_words([(80, 100, "GSTIN/UIN:08NWKFT4719H1Z9"), (80, 200, "LS Dated:12102026 x")])
    c = gstin_candidates(ws)
    assert [x["gstin"] for x in c] == ["08NWKFT4719H1Z9"]


def test_generic_on_phrase_ocr():
    f = generic.parse(phrase_words(PHRASES), page_height=2339)["fields"]
    assert f["seller"]["name"] == "Nova Electric Stores" and f["buyer"]["name"] == "Demo Minerals"
    assert f["seller"]["gstin"] == "08NWKFT4719H1Z9" and f["buyer"]["gstin"] == "08WKTPB2389Q1ZN"
    assert f["invoice_no"] == "GST/1308" and f["invoice_date"] == "2026-10-12"
    assert (f["taxable_total"], f["cgst"], f["round_off"], f["total"]) == ("4258.00", "383.22", "-0.44", "5024.00")


def test_tail_dates_read_dates_glued_to_other_numbers():
    from tia.parsers.common import tail_dates
    assert tail_dates("70168617305931-0c1-26") == ["2026-10-31"]
    assert tail_dates("2388/26-27d128-0ct-26")[-1] == "2026-10-28"
    assert tail_dates("dL-27-0o1-26") == ["2026-10-27"]
    assert tail_dates("no date here 12-34-56") == []


def test_no_builtin_seller_templates_and_local_file_loads(tmp_path, monkeypatch):
    import importlib
    import json as _json
    fresh = importlib.reload(registry)  # the module as shipped, before the test fixture patches it
    try:
        assert fresh.TEMPLATES == {}
        monkeypatch.setenv("TIA_HOME", str(tmp_path))
        assert fresh.templates() == {}
        (tmp_path / "state").mkdir()
        d = {"name": "demo", "seller_gstin": "08crlca7343q1zx", "seller_name": "Demo Supplier", "gst_rate": "5",
             "qty_range": [10, 45], "name_markers": ["DEMOSUPPLIER"]}
        (tmp_path / "state" / "templates.json").write_text(_json.dumps({"templates": [d]}), "utf-8")
        t = fresh.templates()["08CRLCA7343Q1ZX"]
        assert t.qty_range == (10, 45) and t.name_markers == ("DEMOSUPPLIER",)
        with pytest.raises(fresh.TemplateError):
            fresh.template_from_dict(dict(d, seller_gstin="08CRLCA7343Q1Z0"))
        with pytest.raises(fresh.TemplateError):
            fresh.template_from_dict(dict(d, colour="red"))
    finally:
        importlib.reload(registry)


def test_amounts_in_words_follow_their_own_label():
    from decimal import Decimal
    from tia.parsers.generic import words_amounts
    # the total's words end with the tax table header; the tax label is OCR-garbled
    texts = ["Amount Chargeable (in words) E. & O.E",
             "INR Twenty Seven Thousand Eight Hundred Ninety Six Only HSNSAC Taxable CGST SGSTIUTGST Total",
             "Tar Arount (in wors):INR One Thousand Three Hundred Twenty Eight and Forty paise Only"]
    assert words_amounts(texts) == [("total", Decimal("27896.00")), ("tax", Decimal("1328.40"))]
    assert words_amounts(["ndlan Rupaes Sixty Two Thousand Five Hundred Only"]) == [("total", Decimal("62500.00"))]
    assert words_amounts(["Tax Amount (in words)", "INR Ninety Only"]) == [("tax", Decimal("90.00"))]
