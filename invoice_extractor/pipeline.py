"""
Scanned GST invoice extractor
PDF -> page images -> (1) e-invoice QR  (2) local OCR  -> template parser -> validation -> Excel

Usage:  python pipeline.py purchase.pdf out.xlsx
Everything runs locally on CPU/RAM. No data leaves the machine.
"""
import sys, io, json, base64
import numpy as np, cv2, pymupdf, zxingcpp, pandas as pd
from rapidocr_onnxruntime import RapidOCR
from gstin import valid as gstin_valid, STATES
from tally_parser import parse as parse_tally

# ---------- 1. page images ----------
def page_images(pdf):
    """Scanned PDFs hold one image per page: take the embedded image at native
    resolution (re-rendering cannot add detail). Upscale small scans for OCR."""
    doc = pymupdf.open(pdf)
    for i, p in enumerate(doc):
        imgs = p.get_images()
        if len(imgs) == 1:
            raw = doc.extract_image(imgs[0][0])["image"]
            img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        else:  # digital or mixed page: render at 300 dpi
            pix = p.get_pixmap(dpi=300)
            img = cv2.cvtColor(np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n), cv2.COLOR_RGB2BGR)
        yield i, img

def preprocess(img):
    if img.shape[1] < 1500:                        # phone photos ~650 px wide -> 2x
        img = cv2.resize(img, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    return img

# ---------- 2. e-invoice QR (exact data when readable) ----------
def read_einvoice_qr(img):
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    for cand in (g, cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 10)):
        for b in zxingcpp.read_barcodes(cand):
            if b.format == zxingcpp.BarcodeFormat.QRCode and b.text.count(".") >= 2:
                part = b.text.split(".")[1]; part += "=" * (-len(part) % 4)
                j = json.loads(base64.urlsafe_b64decode(part))
                return json.loads(j["data"]) if isinstance(j.get("data"), str) else j
    return None   # keys when found: SellerGstin, BuyerGstin, DocNo, DocDt, TotInvVal, ItemCnt, MainHsnCode, Irn, IrnDt

# ---------- 3. OCR ----------
_ocr = None
def ocr(img):
    global _ocr
    _ocr = _ocr or RapidOCR()          # swap for PaddleOCR-VL / GLM-OCR here for better accuracy
    res, _ = _ocr(img)
    return [[b, t, float(c)] for b, t, c in (res or [])]

# ---------- 4. route + parse ----------
def extract(img):
    qr = read_einvoice_qr(img)
    boxes = ocr(preprocess(img))
    text = " ".join(t for _, t, _ in boxes).upper().replace(" ", "")
    if "KESTREL" in text or ("OUTPUT" in text and "GST" in text and "HSN" in text and "ACKDATE" in text):  # Tally e-invoice layout
        r = parse_tally(boxes); r["method"] = "OCR + rules"
    else:
        r = {"method": "needs VLM / human review", "confidence": "Review",
             "flags": ["layout not recognised (handwritten / other template)"]}
    if qr:   # QR beats OCR for every field it carries
        r.update(seller_gstin=qr.get("SellerGstin"), buyer_gstin=qr.get("BuyerGstin"),
                 invoice_no=qr.get("DocNo"), invoice_date=qr.get("DocDt"),
                 qr_total=qr.get("TotInvVal"), irn=qr.get("Irn"))
        r["method"] += " + QR"
    return r

# ---------- 5. validation ----------
def validate(r):
    f = r.setdefault("flags", [])
    for k in ("seller_gstin", "buyer_gstin"):
        if r.get(k) and not gstin_valid(r[k]): f.append(f"{k} fails checksum")
    s, b = r.get("seller_gstin"), r.get("buyer_gstin")
    if s and b:
        intra = s[:2] == b[:2]
        r["supply_type"] = "Intra-state (CGST+SGST)" if intra else "Inter-state (IGST)"
        if intra and r.get("igst"): f.append("IGST charged on intra-state supply")
        if not intra and r.get("cgst"): f.append("CGST/SGST charged on inter-state supply")
        r["seller_state"] = STATES.get(s[:2]); r["buyer_state"] = STATES.get(b[:2])
    if r.get("qr_total") and r.get("invoice_total") and abs(r["qr_total"] - r["invoice_total"]) > 1:
        f.append("QR total differs from OCR total")
    if f and r.get("confidence") == "High": r["confidence"] = "Review"
    return r

def run(pdf, out):
    rows = []
    for i, img in page_images(pdf):
        r = validate(extract(img)); r["page"] = i + 1
        r["flags"] = "; ".join(r["flags"]); rows.append(r)
        print(f"page {i+1}: {r.get('invoice_no')}  {r.get('invoice_total')}  [{r['confidence']}]")
    df = pd.DataFrame(rows)
    dup = df.duplicated(subset=["invoice_no", "invoice_total"], keep="first") & df["invoice_no"].notna()
    df.loc[dup, "flags"] += "; possible duplicate"
    with pd.ExcelWriter(out) as xw:
        df.to_excel(xw, "Extracted", index=False)
        df[df.confidence != "High"].to_excel(xw, "Review queue", index=False)

if __name__ == "__main__":
    run(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "invoices.xlsx")
