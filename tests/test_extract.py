"""Multi-page merge, duplicate marking and the end-to-end `tia extract` run."""
import json

import pytest

from tests.fake_tally import FakeTally
from tests.synth import KESTREL_QR, generic_invoice, make_jwt, pdf_from_images, render
from tia import cli
from tia.extract import ExtractError, group_pages, mark_duplicates, merge_document, run, to_record
from tia.session import build_profile, lock, new_session
from tia.tally.export import TallySession

NOVA = "08NWKFT4719H1Z9"


def page(n, inv=None, seller=NOVA, marker=None, totals=False, irn=None, total=None, items=None):
    f = {"seller": {"gstin": seller}, "buyer": {}, "consignee": {}}
    if inv:
        f["invoice_no"] = inv
    if irn:
        f["irn"] = irn
    if totals:
        f.update(taxable_total="4258.00", cgst="383.22", sgst="383.22", total=total or "5024.00")
    if items:
        f["items"] = items
    return {"page": n, "source_file": "s.pdf", "page_no": n, "image": f"pages/p{n:04d}.png", "parser": "generic",
            "fields": f, "field_sources": {"total": "ocr"} if totals else {}, "flags": [],
            "page_marker": {"n": marker[0], "of": marker[1], "continued": False} if marker else
            {"n": None, "of": None, "continued": False},
            "has_totals": totals, "qr": {"status": "not_found"}, "words": 100, "ocr_mean_conf": 0.9}


def records(pages):
    docs = group_pages(pages)
    dup = {d["pages"][0]["page"]: d["duplicate_of_page"] for d in docs if "duplicate_of_page" in d}
    recs = [to_record(merge_document(d), f"S-{i:03d}") for i, d in enumerate(docs, 1)]
    mark_duplicates(recs, dup)
    return recs


def test_out_of_order_two_page_invoice_is_merged():
    # like Nova Electric GST/1308: page 2-of-2 (totals) comes BEFORE page 1-of-2 in the PDF
    recs = records([page(46, "GST/1308", marker=(2, 2), totals=True, items=[{"desc": "b"}]),
                    page(47, "9999", seller="08CRLCA7343Q1ZX", totals=True),
                    page(49, "GST/1308", marker=(1, 2), items=[{"desc": "a"}])])
    assert len(recs) == 2
    r = next(r for r in recs if r["invoice_no"] == "GST/1308")
    assert r["pages"] == [49, 46] and r["total"] == "5024.00"
    assert [i["desc"] for i in r["items"]] == ["a", "b"]
    assert any(f["code"] == "PAGES_OUT_OF_ORDER" for f in r["flags"])


def test_unmarked_pages_joined_when_only_one_has_totals():
    recs = records([page(1, "77", totals=False), page(2, "77", totals=True)])
    assert len(recs) == 1 and recs[0]["pages"] == [1, 2]
    assert any(f["code"] == "PAGES_JOINED" for f in recs[0]["flags"])


def test_continuation_page_without_invoice_no_attaches_by_seller_and_marker():
    recs = records([page(5, "GST/1", marker=(1, 2), totals=False), page(6, None, marker=(2, 2), totals=True)])
    assert len(recs) == 1 and recs[0]["pages"] == [5, 6] and recs[0]["total"] == "5024.00"


def test_same_irn_is_duplicate_and_same_amount_is_not():
    irn = "ab" * 32
    recs = records([page(31, "2201/26-27", seller="08CRLCA7343Q1ZX", totals=True, irn=irn),
                    page(32, "2201/26-27", seller="08CRLCA7343Q1ZX", totals=True, irn=irn),
                    page(30, "2229/26-27", seller="08CRLCA7343Q1ZX", totals=True, total="22932.00"),
                    page(44, "2123/26-27", seller="08CRLCA7343Q1ZX", totals=True, total="22932.00")])
    dups = [r for r in recs if r["duplicate_of"]]
    assert len(recs) == 4 and len(dups) == 1
    assert dups[0]["pages"] == [32] and any(f["code"] == "DUPLICATE" and f["severity"] == "block"
                                            for f in dups[0]["flags"])
    assert not next(r for r in recs if r["pages"] == [44])["duplicate_of"]


def test_same_irn_different_key_still_duplicate():
    irn = "cd" * 32
    recs = records([page(1, "A1", totals=True, irn=irn), page(2, "A1-misread", totals=True, irn=irn)])
    assert recs[1]["duplicate_of"] == recs[0]["id"]


def test_amounts_are_strings_never_floats():
    r = records([page(1, "X", totals=True)])[0]
    for k in ("taxable_total", "cgst", "sgst", "total"):
        assert isinstance(r[k], str) and r[k].count(".") == 1 and len(r[k].split(".")[1]) == 2


# ---------------------------------------------------------------- end to end

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    return tmp_path


def _pdf(tmp_path):
    q = make_jwt(KESTREL_QR)
    kestrel = render([(80, 80, "KESTREL CHEMICALS PVT LTD"), (80, 130, "GSTIN/UIN: 08CRLCA7343Q1ZX")], qr_text=q)
    p2 = render(generic_invoice(page_marker="Page 2 of 2"))
    p1 = render(generic_invoice(page_marker="Page 1 of 2", with_totals=False))
    pdf_from_images([kestrel, kestrel, p2, p1], tmp_path / "batch.pdf")
    return tmp_path / "batch.pdf"


def test_extract_end_to_end_with_real_ocr(home, tmp_path):
    s = run("S1", [str(_pdf(tmp_path))], ocr="rapid", progress=lambda _: None, check_profile=False)
    assert s["pages"] == 4 and s["invoices"] == 3 and s["duplicates"] == 1 and s["multi_page"] == 1
    assert s["qr_decoded_pages"] == 2
    data = json.loads((home / "state" / "S1" / "invoices.json").read_text("utf-8"))
    ag, dup, nova = data["invoices"]
    assert ag["source"] == "qr" and ag["invoice_no"] == "2189/26-27" and ag["total"] == "22934.00"
    assert ag["field_sources"]["total"] == "qr" and ag["invoice_date"] == "2026-10-08"
    assert dup["duplicate_of"] == ag["id"]
    assert nova["pages"] == [4, 3] and nova["invoice_no"] == "GST/1308"
    assert nova["seller"]["gstin"] == NOVA and nova["buyer"]["gstin"] == "08WKTPB2389Q1ZN"
    assert (nova["taxable_total"], nova["cgst"], nova["total"]) == ("4258.00", "383.22", "5024.00")
    assert (home / "state" / "S1" / "pages" / "p0001.png").exists()
    # re-run refuses without --force, then backs up
    with pytest.raises(ExtractError) as e:
        run("S1", [str(tmp_path / "batch.pdf")], ocr="none", progress=lambda _: None, check_profile=False)
    assert e.value.code == "EXTRACT_EXISTS"
    run("S1", [str(tmp_path / "batch.pdf")], ocr="rapid", force=True, progress=lambda _: None,
        check_profile=False)
    assert list((home / "state" / "S1").glob("invoices.*.bak.json"))


def test_cli_extract_requires_locked_session(home, tmp_path, capsys):
    pdf = tmp_path / "one.pdf"
    pdf_from_images([render([(80, 80, "x")], qr_text=make_jwt(KESTREL_QR))], pdf)
    assert cli.main(["extract", str(pdf), "--session", "nope", "--ocr", "none"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "SESSION_NOT_LOCKED"
    with FakeTally() as fake:
        ts = TallySession(port=fake.port, timeout=5)
        new_session("S2", build_profile(ts, "Demo Minerals", expect_gstin="08WKTPB2389Q1ZN"))
        lock("S2")
    assert cli.main(["extract", str(pdf), "--session", "S2", "--ocr", "none", "--offline"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["invoices"] == 1 and out["qr_decoded_pages"] == 1 and out["offline"] is True
    assert cli.main(["extract", str(tmp_path / "missing.pdf"), "--session", "S2", "--force"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "INPUT_ERROR"


def test_many_pdfs_one_invoice_each_and_split_across_files(home, tmp_path):
    """Folder of single-invoice PDFs; one invoice's two pages are in separate files, page 2 sorts first."""
    d = tmp_path / "inbox"
    d.mkdir()
    pdf_from_images([render([(80, 80, "KESTREL CHEMICALS PVT LTD")], qr_text=make_jwt(KESTREL_QR))], d / "bill1.pdf")
    pdf_from_images([render(generic_invoice(page_marker="Page 2 of 2"))], d / "bill2.pdf")
    pdf_from_images([render(generic_invoice(page_marker="Page 1 of 2", with_totals=False))], d / "bill3.pdf")
    pdf_from_images([render(generic_invoice(inv_no="GST/1400", total="5,024.00"))], d / "bill10.pdf")
    s = run("M", [str(d)], ocr="rapid", progress=lambda _: None, check_profile=False)
    assert s["pages"] == 4 and s["files"] == 4 and s["invoices"] == 3 and s["duplicates"] == 0
    recs = json.loads((home / "state" / "M" / "invoices.json").read_text("utf-8"))["invoices"]
    split = next(r for r in recs if r["invoice_no"] == "GST/1308")
    assert [r["file"].split("\\")[-1].split("/")[-1] for r in split["page_refs"]] == ["bill3.pdf", "bill2.pdf"]
    assert split["total"] == "5024.00"
    other = next(r for r in recs if r["invoice_no"] == "GST/1400")
    assert other["duplicate_of"] is None  # same seller, same amount, different invoice no: not a duplicate


# ---- shapes from the 58-page sample

KESTREL = "08CRLCA7343Q1ZX"


def ag(n, inv, taxable="21842.00", total="22934.00", date="2026-10-08", digits=()):
    p = page(n, inv, seller=KESTREL, totals=True, total=total)
    p["fields"].update(taxable_total=taxable, invoice_date=date)
    p["digit_tokens"] = list(digits)
    return p


def test_same_seller_and_invoice_no_with_equal_amounts_is_a_duplicate():
    recs = records([ag(25, "2260/26-27"), ag(27, "2260/26-27")])
    dup = next(r for r in recs if r["pages"] == [27])
    assert dup["duplicate_of"] == next(r for r in recs if r["pages"] == [25])["id"]
    assert any(f["code"] == "DUPLICATE" and f["severity"] == "block" for f in dup["flags"])


def test_same_invoice_no_with_different_amounts_is_a_conflict_for_the_user():
    # page 25 misread as 2260/26-27 (page 27's number), different amounts: neither silently
    # a duplicate nor silently a separate bill
    recs = records([ag(25, "2260/26-27", taxable="20000.00", total="21000.00"), ag(27, "2260/26-27")])
    a, b = sorted(recs, key=lambda r: r["pages"])
    assert not a["duplicate_of"] and not b["duplicate_of"]
    assert a["conflict_with"] == [b["id"]] and b["conflict_with"] == [a["id"]]
    for r in (a, b):
        f = next(f for f in r["flags"] if f["code"] == "POSSIBLE_DUPLICATE_CONFLICT")
        assert f["severity"] == "warn" and "21000.00" in f["msg"] and "22934.00" in f["msg"]
    # an unread amount is not "equal" either
    recs = records([ag(25, "2260/26-27", taxable=None, total=None), ag(27, "2260/26-27")])
    assert all(r["conflict_with"] and not r["duplicate_of"] for r in recs)


def test_conflict_pair_goes_to_review_and_shows_side_by_side(locked):
    from datetime import date
    from tia import validate as V
    from tia.dashboard.server import duplicates
    from tia.state import State
    sid, *_ = locked
    recs = records([ag(25, "2260/26-27", taxable="20000.00", total="21000.00"), ag(27, "2260/26-27")])
    with State(sid) as st:
        st.import_extraction(recs, {"pages": 2})
        V.run_session(st, today=date(2026, 11, 24))
        bills = st.bills()
        assert all(b["status"] == "review" and b["triage"] != "auto_ok" for b in bills)
        assert all("POSSIBLE_DUPLICATE_CONFLICT" in b["triage_reasons"] or b["triage"] == "blocked" for b in bills)
        g = [x for x in duplicates(bills) if x["kind"] == "conflict"]
        assert len(g) == 1 and len(g[0]["detail"]) == 2 and all(d["page_images"] for d in g[0]["detail"])


def test_probable_duplicate_needs_near_invoice_digits():
    # page 31: invoice no unreadable, OCR saw '21892027' (2189/26-27 with one digit wrong)
    recs = records([ag(31, None, digits=["21892027", "172621369887505"]), ag(32, "2189/26-27")])
    dup = next(r for r in recs if r["pages"] == [31])
    assert dup["duplicate_of"] == next(r for r in recs if r["pages"] == [32])["id"]
    assert "probable duplicate" in next(f["msg"] for f in dup["flags"] if f["code"] == "DUPLICATE")


def test_identical_amounts_without_number_evidence_are_not_duplicates():
    # pages 30 (2229, faded, number unread) and 44 (2123): same amounts, different bills
    recs = records([ag(30, None, taxable="22534.75", total="23661.00", date=None, digits=["22292617"]),
                    ag(44, "2123/26-27", taxable="22534.75", total="23661.00", date="2026-10-01")])
    assert not any(r["duplicate_of"] for r in recs)
    # and a conflicting date blocks it even with a near number
    recs = records([ag(1, None, date="2026-10-12", digits=["21232627"]), ag(2, "2123/26-27", date="2026-10-01")])
    assert not any(r["duplicate_of"] for r in recs)


def test_page2_without_seller_joins_the_single_continued_page():
    p49 = page(49, "GST/1308", seller="08NWKFT4719H1Z9")
    p49["page_marker"]["continued"] = True
    p46 = page(46, None, seller=None, marker=(2, None), totals=True)
    recs = records([p46, ag(47, "2300/26-27"), p49])
    r = next(r for r in recs if r["invoice_no"] == "GST/1308")
    assert r["pages"] == [49, 46] and len(recs) == 2
    # two open 'continued' pages: ambiguous, nothing is joined
    p50 = page(50, "GST/1400", seller="08NWKFT4719H1Z9")
    p50["page_marker"]["continued"] = True
    recs = records([p46, p49, p50])
    assert len(recs) == 3


def test_buyer_gstin_equal_to_seller_is_cleared_and_flagged_unread():
    # page 58 shape: the letterhead GSTIN was read twice, once into the buyer field
    p = page(58, "279", seller="08VRMPK5307W1Z8", totals=True)
    p["fields"]["buyer"] = {"gstin": "08VRMPK5307W1Z8", "state_code": "08", "name": "Demo Minerals"}
    p["field_sources"]["buyer.gstin"] = "ocr"
    p["flags"] = [{"code": "GSTIN_OCR_REPAIRED", "severity": "info", "msg": "buyer GSTIN repaired 08VRMPK53O7W1Z8"},
                  {"code": "BUYER_GSTIN_OCR_NOISE", "severity": "info", "msg": "noise"}]
    rec = to_record(merge_document({"pages": [p]}), "S-001")
    assert rec["buyer"]["gstin"] is None and rec["buyer"]["state_code"] is None
    assert rec["buyer"]["name"] == "Demo Minerals"  # only the GSTIN is cleared
    assert "buyer.gstin" not in rec["field_sources"]
    codes = [f["code"] for f in rec["flags"]]
    assert "BUYER_GSTIN_WAS_SELLER" in codes and "GSTIN_OCR_REPAIRED" not in codes
    assert "BUYER_GSTIN_OCR_NOISE" not in codes
    assert rec["seller"]["gstin"] == "08VRMPK5307W1Z8"


def test_buyer_gstin_different_from_seller_is_kept():
    p = page(1, "279", seller="08VRMPK5307W1Z8", totals=True)
    p["fields"]["buyer"] = {"gstin": "08WKTPB2389Q1ZN"}
    rec = to_record(merge_document({"pages": [p]}), "S-001")
    assert rec["buyer"]["gstin"] == "08WKTPB2389Q1ZN"
    assert "BUYER_GSTIN_WAS_SELLER" not in [f["code"] for f in rec["flags"]]


def test_layout_learned_from_a_real_ocr_scan_reads_the_next_extraction(home, tmp_path):
    """Real OCR: the multi-page synthetic bill teaches its seller's layout; a new batch is read with it."""
    from tia import layout
    pdf = _pdf(tmp_path)
    run("S1", [str(pdf)], ocr="rapid", progress=lambda _: None, check_profile=False)
    assert (home / "state" / "S1" / "words" / "p0004.json").exists()
    nova = json.loads((home / "state" / "S1" / "invoices.json").read_text("utf-8"))["invoices"][2]
    r = layout.learn("S1", nova)
    assert r["learned"] and "total" in r["fields"], r
    s = run("S2", [str(pdf)], ocr="rapid", progress=lambda _: None, check_profile=False)
    nova2 = json.loads((home / "state" / "S2" / "invoices.json").read_text("utf-8"))["invoices"][2]
    assert s["invoices"] == 3 and nova2["layout"]["from_bill"] == nova["id"]
    assert set(r["fields"]) <= set(nova2["layout"]["agreed"]) and nova2["layout"]["filled"] == []
