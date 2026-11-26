"""Synthetic invoice pages for tests: rendered text + an IRP-style signed QR (JWT)."""
from __future__ import annotations

import base64
import io
import json

import cv2
import numpy as np
import pymupdf
import segno
from PIL import Image, ImageDraw, ImageFont


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def make_jwt(data: dict) -> str:
    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    payload = b64url(json.dumps({"data": json.dumps(data), "iss": "NIC"}).encode())
    return f"{header}.{payload}.{b64url(b'signature-not-verified')}"


KESTREL_QR = {"SellerGstin": "08CRLCA7343Q1ZX", "BuyerGstin": "08WKTPB2389Q1ZN", "DocNo": "2189/26-27",
            "DocTyp": "INV", "DocDt": "08/10/2026", "TotInvVal": 22934, "ItemCnt": 1,
            "MainHsnCode": "25210090", "Irn": "a" * 63 + "1", "IrnDt": "2026-10-08 11:20:00"}


def qr_image(text: str, scale: int) -> Image.Image:
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="png", scale=scale, border=4)
    return Image.open(io.BytesIO(buf.getvalue())).convert("RGB")


def render(lines: list[tuple[int, int, str]], *, qr_text: str | None = None, qr_scale: int = 3,
           size=(1654, 2339), font_size=30) -> np.ndarray:
    """lines: (x, y, text) in pixels on an A4 page at 200 dpi. Returns BGR."""
    img = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=font_size)
    for x, y, t in lines:
        d.text((x, y), t, fill="black", font=font)
    if qr_text:
        q = qr_image(qr_text, qr_scale)
        img.paste(q, (size[0] - q.width - 80, 120))
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


def generic_invoice(inv_no="GST/1308", date="12-10-2026", seller="Nova Electric Stores",
                    seller_gstin="08NWKFT4719H1Z9", buyer="Demo Minerals", buyer_gstin="08WKTPB2389Q1ZN",
                    taxable="4,258.00", cgst="383.22", sgst="383.22", round_off="-0.44", total="5,024.00",
                    words="Rupees Five Thousand Twenty Four Only", page_marker=None, with_totals=True):
    L = [(80, 80, "TAX INVOICE"), (80, 160, seller), (80, 210, "Main Road, Bhilwara"),
         (80, 260, f"GSTIN: {seller_gstin}"),
         (80, 380, "Bill To:"), (80, 430, buyer), (80, 480, f"GSTIN: {buyer_gstin}"),
         (900, 380, f"Invoice No: {inv_no}"), (900, 430, f"Dated: {date}"),
         (80, 620, "Description        HSN        Qty      Rate      Amount"),
         (80, 680, "Electric cable     85444999   10 Mtr   425.80    4,258.00")]
    if page_marker:
        L.append((700, 2200, page_marker))
    if with_totals:
        L += [(900, 900, f"Taxable Value {taxable}"), (900, 960, f"CGST @9% {cgst}"),
              (900, 1020, f"SGST @9% {sgst}"), (900, 1080, f"Round Off {round_off}"),
              (900, 1140, f"Grand Total {total}"), (80, 1260, words)]
    else:
        L.append((80, 900, "continued on next page ..."))
    return L


def pdf_from_images(images: list[np.ndarray], path) -> None:
    """A 'scanned' PDF: each page holds exactly one embedded image."""
    doc = pymupdf.open()
    for img in images:
        ok, png = cv2.imencode(".png", img)
        h, w = img.shape[:2]
        page = doc.new_page(width=595, height=595 * h / w)
        page.insert_image(page.rect, stream=png.tobytes())
    doc.save(str(path))
