from decimal import Decimal

import cv2
import numpy as np
import pymupdf
import pytest

from tests.synth import KESTREL_QR, b64url, make_jwt, pdf_from_images, render
from tia.ingest import IngestError, expand_inputs, load_pages
from tia.qr import decode_jwt_payload, einvoice_fields, read_einvoice_qr


def test_jwt_decode_keeps_amounts_exact():
    p = decode_jwt_payload(make_jwt(dict(KESTREL_QR, TotInvVal=22934.1)))
    assert isinstance(p["TotInvVal"], Decimal) and p["TotInvVal"] == Decimal("22934.1")
    f = einvoice_fields(p)
    assert f["total"] == "22934.10" and f["invoice_date"] == "2026-10-08"
    assert f["seller_gstin"] == "08CRLCA7343Q1ZX" and f["irn"].endswith("1")


def test_jwt_decode_rejects_other_payloads():
    assert decode_jwt_payload("not a jwt") is None
    assert decode_jwt_payload("a.b.c") is None
    assert decode_jwt_payload("a." + b64url(b'{"foo": 1}') + ".c") is None
    assert decode_jwt_payload("a." + b64url(b'{"data": "not json"}') + ".c") is None


def test_read_qr_from_page():
    img = render([(80, 80, "TAX INVOICE")], qr_text=make_jwt(KESTREL_QR), qr_scale=3)
    r = read_einvoice_qr(img)
    assert r.status == "decoded" and r.payload["DocNo"] == "2189/26-27"


def test_low_resolution_qr_says_rescan():
    img = render([(80, 80, "TAX INVOICE")], qr_text=make_jwt(KESTREL_QR), qr_scale=3)
    small = cv2.resize(img, None, fx=0.36, fy=0.36, interpolation=cv2.INTER_AREA)  # ~1 px per module
    r = read_einvoice_qr(small)
    assert r.status == "unreadable"  # found, not decodable
    assert r.px_per_module < 2 and "300 DPI" in r.message
    tiny = cv2.resize(img, None, fx=0.22, fy=0.22, interpolation=cv2.INTER_AREA)
    assert read_einvoice_qr(tiny).status == "not_found"  # too small to even be located


def test_non_einvoice_qr():
    img = render([(80, 80, "PAY")], qr_text="upi://pay?pa=shop@bank&am=100", qr_scale=6)
    assert read_einvoice_qr(img).status == "not_einvoice"


def test_no_qr():
    assert read_einvoice_qr(render([(80, 80, "hello")])).status == "not_found"


def test_scanned_pdf_keeps_native_resolution(tmp_path):
    img = render([(80, 80, "PAGE ONE")], size=(1240, 1754))
    pdf_from_images([img, img], tmp_path / "scan.pdf")
    pages = list(load_pages([tmp_path / "scan.pdf"]))
    assert [p.index for p in pages] == [1, 2]
    assert pages[0].method == "embedded" and pages[0].width == 1240 and pages[0].height == 1754
    assert 140 < pages[0].dpi < 160   # 1240 px across 595 pt (8.26 in)


def test_digital_pdf_is_rendered_at_300dpi(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 72), "Digital invoice text, not a scan")
    doc.save(str(tmp_path / "digital.pdf"))
    p = next(load_pages([tmp_path / "digital.pdf"]))
    assert p.method == "rendered" and p.dpi == 300 and abs(p.width - 595 / 72 * 300) <= 1


def test_rotated_scan_page(tmp_path):
    img = render([(80, 80, "ROT")], size=(800, 1200))
    pdf_from_images([img], tmp_path / "r.pdf")
    doc = pymupdf.open(tmp_path / "r.pdf")
    doc[0].set_rotation(90)
    doc.save(str(tmp_path / "r90.pdf"))
    p = next(load_pages([tmp_path / "r90.pdf"]))
    assert (p.width, p.height) == (1200, 800)


def test_folder_expansion_natural_order(tmp_path):
    for n in ("bill10.png", "bill2.png", "notes.txt"):
        (tmp_path / n).write_bytes(cv2.imencode(".png", np.full((50, 50, 3), 255, np.uint8))[1].tobytes()
                                   if n.endswith(".png") else b"x")
    assert [p.name for p in expand_inputs([tmp_path])] == ["bill2.png", "bill10.png"]
    pages = list(load_pages([tmp_path]))
    assert [p.method for p in pages] == ["image", "image"] and pages[1].index == 2


def test_ingest_errors(tmp_path):
    with pytest.raises(IngestError, match="not found"):
        expand_inputs([tmp_path / "missing.pdf"])
    (tmp_path / "a.txt").write_text("x")
    with pytest.raises(IngestError, match="not a PDF"):
        expand_inputs([tmp_path / "a.txt"])
    (tmp_path / "bad.pdf").write_bytes(b"not a pdf")
    with pytest.raises(IngestError, match="cannot open"):
        list(load_pages([tmp_path / "bad.pdf"]))
    with pytest.raises(IngestError, match="no PDF"):
        expand_inputs([tmp_path / "empty"] if (tmp_path / "empty").mkdir() is None else [])
